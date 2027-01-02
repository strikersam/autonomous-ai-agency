"""tests/test_seo_fixer.py - repo-aware SEO auto-fixer tests (issue #533)."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from models.seo_audit import SeoFixRequest
from services.seo_fixer import SeoFixer, _humanize_filename, run_fixes
from services.seo_tags import alt_from_src, iter_start_tags

BROKEN_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>Test Page</title>
</head>
<body>
    <p>Welcome to our store where we sell hand forged garden tools that last for decades and ship worldwide.</p>
    <img src="img/hero-banner_2.png">
    <a href="https://external.example.org" target="_blank">External</a>
    <script src="//cdn.example.com/lib.js"></script>
</body>
</html>
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text(BROKEN_HTML, encoding="utf-8")
    (tmp_path / "about").mkdir()
    (tmp_path / "about" / "index.html").write_text(BROKEN_HTML, encoding="utf-8")
    # a directory that must be skipped
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.html").write_text("<html></html>", encoding="utf-8")
    return tmp_path


class TestHumanize:
    def test_humanize_filename(self):
        assert _humanize_filename("img/hero-banner_2.png") == "Hero banner 2"
        assert _humanize_filename("x/y/team-photo.jpg?v=2") == "Team photo"


class TestDryRun:
    def test_dry_run_does_not_write(self, repo: Path):
        before = (repo / "index.html").read_text()
        result = run_fixes(SeoFixRequest(
            repo_path=str(repo), base_url="https://example.com", apply=False,
        ))
        assert result.dry_run
        assert (repo / "index.html").read_text() == before
        assert not (repo / "robots.txt").exists()
        assert result.files_scanned == 2  # node_modules skipped
        assert result.actions, "dry run must still report proposed actions"
        assert all(not a.applied for a in result.actions)

    def test_dry_run_produces_diffs(self, repo: Path):
        result = run_fixes(SeoFixRequest(
            repo_path=str(repo), base_url="https://example.com", apply=False,
        ))
        modified = [a for a in result.actions if a.action == "modified"]
        assert modified
        assert any("+++" in a.diff for a in modified)


class TestApply:
    @pytest.fixture
    def applied(self, repo: Path):
        result = run_fixes(SeoFixRequest(
            repo_path=str(repo), base_url="https://example.com",
            site_name="Example Store", default_lang="en", apply=True,
        ))
        return repo, result

    def test_html_fixes_applied(self, applied):
        repo, _result = applied
        content = (repo / "index.html").read_text()
        assert '<meta charset="utf-8">' in content
        assert 'name="viewport"' in content
        assert '<html lang="en">' in content
        assert 'name="description"' in content
        assert '<link rel="canonical" href="https://example.com">' in content
        assert 'property="og:title"' in content
        assert 'name="twitter:card"' in content

    def test_image_alt_added(self, applied):
        repo, _result = applied
        content = (repo / "index.html").read_text()
        assert 'alt="Hero banner 2"' in content

    def test_noopener_added(self, applied):
        repo, _ = applied
        content = (repo / "index.html").read_text()
        assert 'rel="noopener"' in content

    def test_protocol_relative_rewritten(self, applied):
        repo, _ = applied
        content = (repo / "index.html").read_text()
        assert 'src="https://cdn.example.com/lib.js"' in content
        assert 'src="//cdn.example.com' not in content

    def test_geo_files_created(self, applied):
        repo, _result = applied
        assert (repo / "robots.txt").exists()
        robots = (repo / "robots.txt").read_text()
        assert "Sitemap: https://example.com/sitemap.xml" in robots

        assert (repo / "sitemap.xml").exists()
        sitemap = (repo / "sitemap.xml").read_text()
        assert "<loc>https://example.com</loc>" in sitemap
        assert "<loc>https://example.com/about</loc>" in sitemap

        assert (repo / "llms.txt").exists()
        llms = (repo / "llms.txt").read_text()
        assert llms.startswith("# Example Store")

    def test_canonical_url_for_subpage(self, applied):
        repo, _ = applied
        content = (repo / "about" / "index.html").read_text()
        assert '<link rel="canonical" href="https://example.com/about">' in content

    def test_result_counters(self, applied):
        _, result = applied
        assert not result.dry_run
        assert result.files_modified == 2
        assert result.files_created == 3  # robots.txt, sitemap.xml, llms.txt
        assert result.suggestions >= 1   # security headers suggestion
        assert "applied" in result.summary

    def test_fixed_files_are_idempotent(self, applied):
        repo, _ = applied
        second = run_fixes(SeoFixRequest(
            repo_path=str(repo), base_url="https://example.com", apply=True,
        ))
        assert second.files_modified == 0
        assert second.files_created == 0

    def test_fixed_page_passes_audit_checks(self, applied):
        """The fixer's output must satisfy the audit engine's fixable checks."""
        repo, _ = applied
        from services.seo_audit import analyze_page

        content = (repo / "index.html").read_text()
        findings = analyze_page("https://example.com/", content,
                                headers={"content-type": "text/html"})
        fired = {i.check_code for i in findings.issues}
        for code in ("validation_missing_charset", "validation_missing_viewport",
                     "validation_missing_lang", "meta_desc_missing",
                     "canonical_missing", "social_missing_twitter_card",
                     "security_unsafe_cross_origin_links",
                     "security_protocol_relative_resources",
                     "image_missing_alt_attribute"):
            assert code not in fired, f"fixer failed to remediate {code}"


class TestScoping:
    def test_include_checks_restricts_fixes(self, repo: Path):
        result = run_fixes(SeoFixRequest(
            repo_path=str(repo), base_url="https://example.com",
            include_checks=["validation_missing_charset"], apply=True,
        ))
        content = (repo / "index.html").read_text()
        assert '<meta charset="utf-8">' in content
        assert 'name="viewport"' not in content
        assert not (repo / "llms.txt").exists()
        assert result.files_created == 0

    def test_missing_repo_path(self, tmp_path: Path):
        result = run_fixes(SeoFixRequest(repo_path=str(tmp_path / "does-not-exist")))
        assert result.files_scanned == 0
        assert "does not exist" in result.summary

    def test_security_header_suggestion_for_netlify(self, repo: Path):
        (repo / "netlify.toml").write_text("[build]\n", encoding="utf-8")
        result = run_fixes(SeoFixRequest(repo_path=str(repo), apply=False))
        suggestions = [a for a in result.actions if a.action == "suggested"]
        assert any("netlify.toml" in a.file_path for a in suggestions)
        assert any("Content-Security-Policy" in a.diff for a in suggestions)

    def test_lazy_loading_added_below_fold_only(self, tmp_path: Path):
        (tmp_path / "page.html").write_text(
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>X</title>'
            '</head><body><img src="hero.png" alt="Hero">'
            '<img src="a.png" alt="A"><img src="b.png" alt="B"></body></html>',
            encoding="utf-8",
        )
        run_fixes(SeoFixRequest(repo_path=str(tmp_path), apply=True,
                                include_checks=["image_not_lazy_loaded"]))
        content = (tmp_path / "page.html").read_text()
        # hero image stays eager; the two below-the-fold images become lazy
        assert content.count('loading="lazy"') == 2
        assert '<img src="hero.png" alt="Hero">' in content

    def test_image_size_attributes_with_real_image(self, tmp_path: Path):
        from PIL import Image

        (tmp_path / "img").mkdir()
        Image.new("RGB", (320, 200)).save(tmp_path / "img" / "photo.png")
        (tmp_path / "page.html").write_text(
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>X</title>'
            '</head><body><img src="img/photo.png" alt="Photo"></body></html>',
            encoding="utf-8",
        )
        run_fixes(SeoFixRequest(repo_path=str(tmp_path), apply=True,
                                include_checks=["image_missing_size_attributes"]))
        content = (tmp_path / "page.html").read_text()
        assert 'width="320" height="200"' in content


def _fix_page(tmp_path: Path, body: str, *checks: str, html_attrs: str = "", **request) -> str:
    """Apply *checks* to a page holding *body* and return the resulting file."""
    page = tmp_path / "page.html"
    page.write_text(
        f"<!DOCTYPE html><html{html_attrs}><head><title>X</title></head><body>{body}</body></html>",
        encoding="utf-8",
    )
    run_fixes(SeoFixRequest(repo_path=str(tmp_path), apply=True,
                            include_checks=list(checks), **request))
    return page.read_text(encoding="utf-8")


ALT = "image_missing_alt_attribute"
NOOPENER = "security_unsafe_cross_origin_links"
LANG = "validation_missing_lang"


class TestQuoteAwareTags:
    @pytest.mark.parametrize(("tag", "expected"), [
        ('<img src="team-photo.jpg" title="Prezzo > 10">',
         '<img src="team-photo.jpg" title="Prezzo > 10" alt="Team photo">'),
        ("<img title='a > b' src='team-photo.jpg'/>",
         "<img title='a > b' src='team-photo.jpg' alt=\"Team photo\"/>"),
        ('<img title="say alt=x" src="team-photo.jpg" />',
         '<img title="say alt=x" src="team-photo.jpg" alt="Team photo" />'),
        ("<img src=team-photo.jpg title=it's>",
         "<img src=team-photo.jpg title=it's alt=\"Team photo\">"),
        ("""<img src='a"b-team.jpg'>""", """<img src='a"b-team.jpg' alt="A&quot;b team">"""),
    ])
    def test_image(self, tmp_path: Path, tag: str, expected: str):
        assert f"<body>{expected}</body>" in _fix_page(tmp_path, tag, ALT)

    def test_reported_image_keeps_its_title(self, tmp_path: Path):
        tag = '<img src="p.jpg" title="Prezzo > 10">'
        assert f"<body>{tag}</body>" in _fix_page(tmp_path, tag, ALT)

    @pytest.mark.parametrize(("tag", "expected"), [
        ('<a href="x" target="_blank" title="Home > Menu">',
         '<a href="x" target="_blank" title="Home > Menu" rel="noopener">'),
        ('<a title="Home > Menu" href="x" target="_blank">',
         '<a title="Home > Menu" href="x" target="_blank" rel="noopener">'),
        ('<a rel="nofollow" title="a > b" target="_blank" href="x">',
         '<a rel="nofollow noopener" title="a > b" target="_blank" href="x">'),
        ('<a rel=nofollow target="_blank" href="x">',
         '<a rel="nofollow noopener" target="_blank" href="x">'),
        ('<a data-rel="box" target="_blank" href="x">',
         '<a data-rel="box" target="_blank" href="x" rel="noopener">'),
        ('<a data-note="target=\'_blank\'" href="x">', '<a data-note="target=\'_blank\'" href="x">'),
    ])
    def test_link(self, tmp_path: Path, tag: str, expected: str):
        assert f"<body>{expected}t</a></body>" in _fix_page(tmp_path, f"{tag}t</a>", NOOPENER)

    def test_html_tag(self, tmp_path: Path):
        content = _fix_page(tmp_path, "", LANG, html_attrs=' data-x="a > b"', default_lang="it")
        assert '<html lang="it" data-x="a > b"><head>' in content

    def test_head_tag(self, tmp_path: Path):
        (tmp_path / "page.html").write_text(
            '<html><head data-x="a > b"><title>X</title></head></html>', encoding="utf-8")
        run_fixes(SeoFixRequest(repo_path=str(tmp_path), apply=True,
                                include_checks=["validation_missing_charset"]))
        assert '<head data-x="a > b">\n    <meta charset="utf-8"><title>' in (
            tmp_path / "page.html").read_text(encoding="utf-8")

    @pytest.mark.parametrize("body", [
        """<script>el.innerHTML = "<img src='team-photo.jpg'>";</script>""",
        """<script>var h = "<img src='" + url + "'>";</script>""",
        '<!-- <img src="team-photo.jpg"> -->',
        '<textarea><img src="team-photo.jpg"></textarea>',
        '<img src="team-photo.jpg>',  # unclosed quote
    ])
    def test_text_that_is_not_a_tag_is_left_alone(self, tmp_path: Path, body: str):
        assert f"<body>{body}</body>" in _fix_page(tmp_path, body, ALT)

    @pytest.mark.parametrize("body", [
        """<button data-content="<img src='team-photo.jpg'>">i</button>""",
        """<button title="<a href='x' target='_blank'>Docs</a>">i</button>""",
    ])
    def test_markup_inside_an_attribute_is_left_alone(self, tmp_path: Path, body: str):
        assert f"<body>{body}</body>" in _fix_page(tmp_path, body, ALT, NOOPENER)

    @pytest.mark.parametrize("before", ['<div data-x="<!--"></div>', '<div data-x="<script>"></div>'])
    def test_tag_after_such_an_attribute_is_still_fixed(self, tmp_path: Path, before: str):
        content = _fix_page(tmp_path, before + '<img src="team-photo.jpg">', ALT)
        assert before + '<img src="team-photo.jpg" alt="Team photo">' in content

    @pytest.mark.parametrize("body", [
        """<img src="team-photo.jpg" title="{{"><p>hi</p><p title="}}">y</p>""",
        """<div title="{{ "<a target=_blank href=x>" }}">x</div>""",
        """<div title="{{ "<b>go</b><a target=_blank href=x>" }}">x</div>""",
        """<div data-t="{{ f("<a href='x' target='_blank'>") }}">x</div>""",
        """<p>{{ link("<a href='x' target='_blank'>") }}</p>""",
        """<script>const t = "</script-x><a target=_blank href=x>";</script>""",
        "<noembed><a target=_blank href=x></noembed>",
        "<noframes><a target=_blank href=x></noframes>",
        "<plaintext><a target=_blank href=x>go</a></plaintext><a target=_blank href=x>",
    ])
    def test_unclear_or_plain_text_is_left_alone(self, tmp_path: Path, body: str):
        assert f"<body>{body}</body>" in _fix_page(tmp_path, body, ALT, NOOPENER)

    SCRIPT = """<script>const o={a:{}};const t="<a target=_blank href=x><img src=team-photo.jpg>";</script>"""

    @pytest.mark.parametrize("before", [
        "<p>Use {{ to open an expression.</p>", "<p>Use {% here</p><!-- %} -->", "<p title={{>x</p>", "<p title={{>}}",
        """<p title="{{">x</p>""", """<p title="a"b">x</p>""", "<p onclick={() => 1}>x</p>",
    ])
    def test_script_after_stray_template_text_is_left_alone(self, tmp_path: Path, before: str):
        body = before + self.SCRIPT
        assert f"<body>{body}</body>" in _fix_page(tmp_path, body, ALT, NOOPENER)

    @pytest.mark.parametrize("attrs", [
        "{% if a<b %}defer{% endif %}", '{% if a<b and c>d %}defer{% endif %}', 'data-a="1""',
        """data-t="{{ f("<b>") }}" """, "onload={() => go()}",
    ])
    def test_body_of_an_unclear_script_tag_is_left_alone(self, tmp_path: Path, attrs: str):
        body = self.SCRIPT.replace("<script>", f"<script {attrs}>")
        content = _fix_page(tmp_path, body + '<img src="team-photo.jpg">', ALT, NOOPENER)
        assert f'<body>{body}<img src="team-photo.jpg" alt="Team photo"></body>' in content

    @pytest.mark.parametrize("tag", [
        """<div title="{{ "<b>" }} > <a target=_blank href=x>">x</div>""",
        """<div title="{{ "<b>" }} > <img src=team-photo.jpg>" class="y">x</div>""",
        """<div {{ "<b>" }} title="> <a target=_blank href=x>">x</div>""",
        """<div title='<?= t('<b>') ?> > <a target=_blank href=x>'>x</div>""",
    ])
    def test_rest_of_an_unclear_attribute_is_left_alone(self, tmp_path: Path, tag: str):
        content = _fix_page(tmp_path, tag + '<img src="team-photo.jpg">', ALT, NOOPENER)
        assert f'<body>{tag}<img src="team-photo.jpg" alt="Team photo"></body>' in content

    def test_long_template_string_is_left_alone(self, tmp_path: Path):
        text = "x" * 2000
        body = (f"""{{% set h = "{text}<img src='team-photo.jpg'>" %}}"""
                f"""<div title="{{{{ "{text}<a target=_blank href=x>" }}}}">x</div>""")
        assert f"<body>{body}</body>" in _fix_page(tmp_path, body, ALT, NOOPENER)

    def test_comparison_in_a_template_does_not_hide_the_tag(self, tmp_path: Path):
        tag = '<a {% if a<b %}class="x"{% endif %} title="{{ f("a<b") }}" href="x">t</a>'
        content = _fix_page(tmp_path, tag + '<a target="_blank" title="{{ f("a<b") }}">t</a>', NOOPENER)
        assert tag + '<a target="_blank" title="{{ f("a<b") }}" rel="noopener">t</a>' in content

    @pytest.mark.parametrize("before", [
        "<!-->", "<!--->", """<div title="{{ "<b>" }}">x</div>""", '<p title="a"b">x</p>',
        "<button onclick={() => go()}>x</button>", "{{ a < b }}",
    ])
    def test_tag_after_an_unclear_region_is_still_fixed(self, tmp_path: Path, before: str):
        content = _fix_page(tmp_path, before + '<img src="team-photo.jpg">', ALT)
        assert before + '<img src="team-photo.jpg" alt="Team photo">' in content

    def test_quote_in_an_unquoted_rel_is_escaped(self, tmp_path: Path):
        content = _fix_page(tmp_path, '<a target="_blank" rel=one"two>t</a>', NOOPENER)
        assert '<a target="_blank" rel="one&quot;two noopener">t</a>' in content

    @pytest.mark.parametrize("piece", ["<div a=", "<div a=<", "<a x='", "<a {{ ", "<p {x ", "<a x={ "])
    @pytest.mark.parametrize("end", ["", ">", ' b=" >'])
    def test_malformed_input_is_read_in_linear_time(self, piece: str, end: str):
        # Quadratic scanning took over 6 s here; the limit leaves room for a slow machine.
        started = time.perf_counter()
        list(iter_start_tags(piece * 2000 + end, "a"))
        assert time.perf_counter() - started < 2

    def test_tag_after_a_script_is_still_fixed(self, tmp_path: Path):
        body = '<script>if (a <b) {}</script><!-- x --><img src="team-photo.jpg">'
        assert 'src="team-photo.jpg" alt="Team photo">' in _fix_page(tmp_path, body, ALT)


class TestLanguageIsNotGuessed:
    ITALIAN = "<p>Benvenuti nel nostro negozio di attrezzi da giardino forgiati a mano.</p>"

    def test_no_lang_without_a_requested_language(self, tmp_path: Path):
        content = _fix_page(tmp_path, self.ITALIAN, LANG)
        assert "<html><head>" in content

    def test_result_says_what_is_needed(self, tmp_path: Path):
        (tmp_path / "page.html").write_text("<html><body>Ciao</body></html>", encoding="utf-8")
        result = run_fixes(SeoFixRequest(repo_path=str(tmp_path), include_checks=[LANG]))
        assert [(a.check_code, a.action, a.file_path) for a in result.actions] == [
            (LANG, "suggested", "page.html")]
        assert "default_lang" in result.actions[0].description

    def test_requested_language_is_used(self, tmp_path: Path):
        assert '<html lang="it">' in _fix_page(tmp_path, self.ITALIAN, LANG, default_lang="it")

    @pytest.mark.parametrize("attrs", [
        ' [attr.lang]="locale"', ' :lang="locale"', ' lang="{{ locale }}"', " {{ html_attrs }}",
        ' {% if a > b %}class="x"{% endif %}',
    ])
    def test_bound_language_is_left_alone(self, tmp_path: Path, attrs: str):
        content = _fix_page(tmp_path, "", LANG, html_attrs=attrs, default_lang="it")
        assert f"<html{attrs}><head>" in content


class TestScriptAndCommentEnds:
    LINK = '<a target=_blank href=x><img src=team-photo.jpg>'

    @pytest.mark.parametrize("script", [
        """<script><!--\nconst o="<script>", c="</script>", l="{link}";\n// --></script>""",
        """<SCRIPT><!-- x="<script >"; y="</script >"; l="{link}"; --></SCRIPT>""",
        """<script><!-- x="<script>"; y="</script>"; z="<script>"; w="</script>"; l="{link}"; --></script>""",
        """<script><!--> x="<script>"; l="{link}";</script>""",
        """<script>x="<script>"; l="{link}";</script>""",
        """<script><!-- x="<script>"; --> l="{link}";</script>""",
        """<script><!-- x="<script-a>"; l="{link}";</script>""",
        """<script><!-- x="<script\u00a0>"; l="{link}";</script>""",
    ])
    def test_script_ends_where_a_browser_ends_it(self, tmp_path: Path, script: str):
        body = script.replace("{link}", self.LINK)
        content = _fix_page(tmp_path, body + '<img src="team-photo.jpg">', ALT, NOOPENER)
        assert f'<body>{body}<img src="team-photo.jpg" alt="Team photo"></body>' in content

    @pytest.mark.parametrize("comment", [
        "<!-- {link} --!>", "<!----!>", "<!-->", "<!--->", "<!-- {link} -->", "<!--!> {link} -->",
        "<!---!> {link} --!>",
    ])
    def test_comment_ends_where_a_browser_ends_it(self, tmp_path: Path, comment: str):
        body = comment.replace("{link}", self.LINK)
        content = _fix_page(tmp_path, body + '<img src="team-photo.jpg">', ALT, NOOPENER)
        assert f'<body>{body}<img src="team-photo.jpg" alt="Team photo"></body>' in content


class TestOtherAttributes:
    SIZE = "image_missing_size_attributes"

    def test_similar_names_do_not_hide_a_missing_attribute(self, tmp_path: Path):
        from PIL import Image

        Image.new("RGB", (3, 2)).save(tmp_path / "team.png")
        tag = '<img src="team.png" data-alt-text="hint" data-width-unit="px" data-height-unit="px"'
        content = _fix_page(tmp_path, tag + ">", ALT, self.SIZE, LANG,
                            html_attrs=' data-lang-switcher="on"', default_lang="it")
        assert f'{tag} alt="Team" width="3" height="2">' in content
        assert '<html lang="it" data-lang-switcher="on">' in content

    @pytest.mark.parametrize("attr", [
        'height="100"', "height=100", ':height="h"', '[attr.height]="h"', '[height]="h"',
        'width="10"', '[style.width.px]="w"', ':width.prop="w"',
    ])
    def test_no_size_when_one_side_is_set(self, tmp_path: Path, attr: str):
        from PIL import Image

        Image.new("RGB", (320, 200)).save(tmp_path / "team.png")
        tag = f'<img src="team.png" {attr}>'
        assert f"<body>{tag}</body>" in _fix_page(tmp_path, tag, self.SIZE)

    def test_long_numbered_name_is_read_in_linear_time(self):
        start = time.perf_counter()
        alt_from_src("SAM_" + "1" * 30_000 + "a.jpg")
        assert time.perf_counter() - start < 0.5


    @pytest.mark.parametrize("attr", ["th:lang-xmllang", "data-th-lang-xmllang"])
    def test_binding_of_two_attributes_sets_the_language(self, tmp_path: Path, attr: str):
        attrs = f' {attr}="${{#locale.language}}"'
        content = _fix_page(tmp_path, "", LANG, html_attrs=attrs, default_lang="it")
        assert f"<html{attrs}><head>" in content


class TestTemplatesAndFileNames:
    @pytest.mark.parametrize("tag", [
        '<img src="team-photo.jpg" [attr.alt]="t">',
        '<img src="team-photo.jpg" [alt]="n">',
        '<img src="team-photo.jpg" :alt="n">',
        '<img src="team-photo.jpg" v-bind:alt="n">',
        '<img src="team-photo.jpg" ng-attr-alt="{{ n }}">',
        '<img src="team-photo.jpg" th:alt="${n}">',
        '<img src="team-photo.jpg" th:alt-title="#{logo}">',
        '<img src="team-photo.jpg" data-th-alt-title="#{logo}">',
        '<img src="team-photo.jpg" v-bind="attrs">',
        '<img src="team-photo.jpg" data-bind="attr: {alt: n}">',
        '<img src="team-photo.jpg" {{ attrs }}>',
        '<img src="team-photo.jpg" {...attrs}>',
        '<img src="team-photo.jpg" {% if a > b %}alt="x"{% endif %}>',
        '<img src="{{ product.url }}">',
        '<img src="{{ asset("img/team-photo.jpg") }}">',
        '<img src="{{ a > b }}" class="x">',
        '<img src="<%= product.url %>">',
        '<img src="<?php echo $product->url; ?>">',
        '<img src="${product.url}">',
        '<img src="/img/{{ name }}-photo.jpg">',
        '<img :src="productImage">',
        '<img [src]="productImage">',
        "<img src={product.image}>",
        '<img src="$imageUrl">',
        '<img src="__IMG_URL__">',
        '<img src="[image_url]">',
    ])
    def test_no_alt_for_bound_or_templated(self, tmp_path: Path, tag: str):
        assert f"<body>{tag}</body>" in _fix_page(tmp_path, tag, ALT)

    @pytest.mark.parametrize("tag", [
        '<a href="x" target="_blank" [rel]="r">',
        '<a href="x" target="_blank" :rel="r">',
        '<a href="x" target="_blank" rel="{{ r }}">',
        '<a href="x" target="_blank" {{ attrs }}>',
    ])
    def test_no_rel_for_bound_or_templated(self, tmp_path: Path, tag: str):
        assert f"<body>{tag}t</a></body>" in _fix_page(tmp_path, f"{tag}t</a>", NOOPENER)

    def test_templated_href_still_gets_noopener(self, tmp_path: Path):
        content = _fix_page(tmp_path, '<a href="{{ u }}" target="_blank">t</a>', NOOPENER)
        assert '<a href="{{ u }}" target="_blank" rel="noopener">' in content

    def test_no_second_loading_or_size_for_bound(self, tmp_path: Path):
        from PIL import Image

        Image.new("RGB", (3, 2)).save(tmp_path / "a.png")
        body = '<img src="a.png" [width]="w" [loading]="l"><img src="a.png" :width="w" :loading="l">'
        content = _fix_page(tmp_path, body, "image_missing_size_attributes", "image_not_lazy_loaded")
        assert f"<body>{body}</body>" in content

    @pytest.mark.parametrize("src", [
        "IMG_2041.jpg", "img2041.jpg", "DSC01234.JPG", "_MG_1234.jpg", "PXL_20230101_101010.jpg",
        "P1010001.jpg", "12345.png", "image1.png", "photo.jpg", "Screenshot 2024-01-02 at 10.11.12.png",
        "WhatsApp Image 2023-05-01 at 10.22.33.jpeg", "photo-1506744038136-46273834b3fb.jpg",
        "550e8400-e29b-41d4-a716-446655440000.png", "d41d8cd98f00b204e9800998ecf8427e.png",
        "IMG_20230101_101010_HDR.jpg", "DJI_0001.jpg", "FB_IMG_1600000000000.jpg", "MVI_0001.jpg",
        "received_1234567890.jpeg", "SAM_0001.jpg", "signal-2024-01-01-101112_002.jpeg",
        "Schermata 2024-01-01 alle 10.11.12.png", "Bildschirmfoto 2024-01-01 um 10.11.12.png",
        "Capture d’écran 2024-01-01 à 10.11.12.png", "Captura de pantalla 2024-01-01.png",
        "1x1.gif", "p.jpg", "data:image/gif;base64,R0lGODlhAQABAAAAACw=", "https://cdn.example.com/",
    ])
    def test_no_alt_from_a_meaningless_name(self, tmp_path: Path, src: str):
        tag = f'<img src="{src}">'
        assert f"<body>{tag}</body>" in _fix_page(tmp_path, tag, ALT)

    @pytest.mark.parametrize(("src", "alt"), [
        ("img/hero-banner_2.png", "Hero banner 2"), ("caffè.jpg", "Caffè"), ("猫.jpg", "猫"),
        ("iphone15.jpg", "Iphone15"), ("sam.jpg", "Sam"), ("IMG_garden-tools.jpg", "IMG garden tools"),
    ])
    def test_alt_from_a_meaningful_name(self, tmp_path: Path, src: str, alt: str):
        assert f'<img src="{src}" alt="{alt}">' in _fix_page(tmp_path, f'<img src="{src}">', ALT)


class TestHostingDetection:
    CSP = "security_missing_csp"

    def _suggest(self, tmp_path: Path, *files: str):
        for name in files:
            (tmp_path / name).write_text("{}", encoding="utf-8")
        result = run_fixes(SeoFixRequest(repo_path=str(tmp_path), include_checks=[self.CSP]))
        assert len(result.actions) == 1
        return result.actions[0]

    @pytest.mark.parametrize("files", [
        ("netlify.toml", "vercel.json"), ("netlify.toml", "wrangler.toml"),
        ("vercel.json", "wrangler.jsonc"), ("netlify.toml", "vercel.json", "wrangler.json"),
    ])
    def test_several_hosting_files_give_a_neutral_suggestion(self, tmp_path: Path, files):
        action = self._suggest(tmp_path, *files)
        assert action.file_path == "security-headers (server config)"
        assert "Content-Security-Policy: default-src" in action.diff
        for platform_syntax in ("[[headers]]", '"headers"', "/*"):
            assert platform_syntax not in action.diff
        assert all(name in action.description for name in files)

    @pytest.mark.parametrize(("files", "target"), [
        (("netlify.toml",), "netlify.toml"), (("vercel.json",), "vercel.json"),
        (("wrangler.toml", "wrangler.jsonc"), "_headers"), (("wrangler.json",), "_headers"),
        ((), "security-headers (server config)"),
    ])
    def test_one_platform_keeps_its_own_format(self, tmp_path: Path, files, target: str):
        assert self._suggest(tmp_path, *files).file_path == target
