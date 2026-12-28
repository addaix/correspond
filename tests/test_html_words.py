"""The words of an HTML email (``correspond.markup.html_words``): what is kept, what is not, and that no form is slow or fails."""

import time

import pytest

from correspond import Draft
from correspond.markup import html_words
from correspond.rulebook import check, html_text


@pytest.mark.parametrize(
    ("html", "words"),
    [
        ("<p>Hello</p><p>there</p>", "Hello\nthere"),
        ("Hello<br>there<BR/>you", "Hello\nthere\nyou"),
        ("<h2 class=x>Plan</h2><ul><li>one</li><li>two</li></ul>", "Plan\none\ntwo"),
        ("<table><tr><td>a</td><td>b</td></tr></table>", "ab"),
        ("<pre>a\n\n\n\nb</pre>", "a\n\nb"),
        ("A<b>d</b>a", "Ada"),
        ('<a title="1 > 0" href="x">more</a>', "more"),
        ("<a title='<b>'>more</a>", "more"),
        ("<img alt=\"it's\">one<img alt='say \"no\"'>two", "onetwo"),
        ("a &lt;b&gt; &amp;amp; &eacute;&#33;&#x21;", "a <b> &amp; \u00e9!!"),
        ("<STYLE type='text/css'>p > a {}</STYLE >words", "words"),
        ("<style>a</style>one<style>b</style>two", "onetwo"),
        ("<script>if (a < b) { x('<p>') }</script>words", "words"),
        ("<style><!-- p {} --></style>words", "words"),
        ("<styles>words</styles>", "words"),
        ("<!-- <p>no</p> -->words<!---->!<!-- a --!>", "words!"),
        ("<!--[if mso]><p>no</p><![endif]--><![if !mso]>words<![endif]>", "words"),
        ("<!doctype html><?xml version='1.0'?><html>words</html>", "words"),
        ('<p style="a"">Hello Ada</p><p style="b"">There</p>', "Hello Ada\nThere"),
        ("<img alt=Ada's src=x>one <img alt=Ada's src=x>two", "one two"),
        ("<p class=x'>one</p '><p class=x'>two</p '>", "one\ntwo"),
        ("<a title = '1 > 0'>one</a>", "one"),
        ('<a href=http://x.example/?q="a>one</a> <a href=http://x.example/?q="a>two</a>', "one two"),
        ('<p class=a=">one</p><p class=a=">two</p>', "one\ntwo"),
        ('<p =">one</p><p =">two</p>', "one\ntwo"),
        ('<p a="b"=">one</p><p a="b"=">two</p>', "one\ntwo"),
        ('<!a=">one<!b=">two', "onetwo"),
        ('<?a=">one<?b=">two', "onetwo"),
        ('<![if a=">one<![if b=">two', "onetwo"),
        ("<p/title='>'/>one<br/>two", "one\ntwo"),
        ("<style><!-- p{} </style><p>one</p><!-- end --><p>two</p>", "one\ntwo"),
        ('<script>var x = "<!--";</script><p>one</p><!-- end -->two', "onetwo"),
        ('<img alt="<!--">one <!-- x -->two', "one two"),
        ('<img alt="<style>">one <style>x</style>two', "one two"),
        ("<!-- <style> -->one <style>x</style>two", "one two"),
        ("<!--><p>one</p><!-- x -->", "one"),
        ("<!---><p>one</p><!-- x -->", "one"),
        ("<!-- a --!>one<!-- b -->", "one"),
        ("<\u017ftyle>one</style>two", "<\u017ftyle>onetwo"),
        ("<div>one</div><div>two</div>", "one\ntwo"),
        ("<table><tr><td>a</td></tr><tr><td>b</td></tr></table>", "a\nb"),
        ("1 < 2 and 3 > 2", "1 < 2 and 3 > 2"),
        ("I <3 you", "I <3 you"),
        ("", ""),
        ("<style>p {}</style>", ""),
    ],
)
def test_the_words_a_reader_sees(html, words):
    assert html_words(html) == words


@pytest.mark.parametrize(
    "html",
    [
        "<style>words",
        "<!-- words",
        "<script>words",
        "words<a href=",
        "words<a title='x>",
        "<p>words</p><![foo[x]]>",
        "<a title=\"x>words</a>",
        "words &#" + "9" * 5000 + ";",
        "words &#x" + "f" * 5000 + ";",
        "<style>a</style><style>words",
        "words<a title='x><b>",
        "<a title='x' words",
        "<style words </style",
        '<style words a="</style>"',
    ],
    ids=str.split("style comment script tag quote section value number hexadecimal second cut last unended quoted"),
)
def test_html_that_is_cut_off_or_odd_hides_no_words(html):
    assert "words" in html_words(html)


@pytest.mark.parametrize(
    "piece",
    [
        "<a ", "<", "<!--", "<!-- --", "<style ", "<style>", "<script>", "</style", "</style ",
        '<a "', "<a '", "<a \"'", '<a ="', "<a b='", '<a "\' ', '"<a ', "&#", "&#1", "&", "&a",
        "\n", "<![", "<!--><style>", "<p", "</", "<?", '<a ">', "<a '\"<b \"'", " ", "-->",
        '<a" ="', '<a ="<a =\'', "<!-- <style>", "<style ='", "= ", "<a =", '="<a ', "<a = ", '<a b=c"', "<a/", "a=", "<!a='", "/", "<a b='c'",
    ],  # fmt: skip
)
def test_the_time_grows_with_the_size_alone(piece):
    html = piece * (400_000 // len(piece))
    start = time.process_time()
    html_words(html)
    html_words("<p>" + html + ">")
    assert time.process_time() - start < 5  # seconds


@pytest.mark.parametrize(
    "html",
    [
        "<!--" * 50_000, "<a b='" * 50_000, "</a" * 50_000, "<![CDATA[" * 50_000, "<![endif]" * 50_000,
        "<title>" + "</titl" * 50_000, "<div style='" + "border-top:" * 50_000 + "'>",
        "<blockquote style='" + "border-left:" * 50_000 + "'>",
        "<img src=cid:a width='1" + " " * 100_000 + "x'>", "<a " + "b='c\" " * 50_000 + ">",
        "<div style='border-top:solid'>" + " <b></b>" * 50_000, "x" * 400_000 + "<img src=cid:a>" * 20_000,
    ],
    ids=lambda html: html[:24],
)  # fmt: skip
def test_the_rulebook_reads_no_html_slowly(html):
    began = time.perf_counter()
    html_text(html, quoted=False, signature=False, links=[])
    assert time.perf_counter() - began < 5  # a few tenths; the square of the size takes minutes


@pytest.mark.parametrize("odd", ["&#" + "9" * 5000 + ";", "<![foo]>", "<![foo[x]]>", "<a b='x>"])
def test_the_rulebook_reads_what_odd_html_says_beside_it(odd):
    found = check(Draft(text="", native={"html": f"<p>Dear [Name],</p>{odd}<p>Bye</p>"}), when="send")
    assert found.blocking and "[Name]" in str(found)


def test_a_tag_s_first_attribute_counts_as_in_a_browser():
    assert html_text("<div class=gmail_quote class=x>old</div>new", quoted=False) == "new"
    assert html_text("<div class='a>b' class=gmail_quote>mine</div>", quoted=False) == "mine"


def test_a_script_that_is_never_closed_hides_the_rest_as_in_a_browser():
    assert html_text("<p>one</p><script>var a = '[Name]'") == "one"
