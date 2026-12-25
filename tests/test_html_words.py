"""The words of an HTML email (``correspond.channels.mail._html_text``): what is kept, what is not, and that no form is slow or fails."""

import time

import pytest

from correspond.channels.mail import _html_text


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
        ("1 < 2 and 3 > 2", "1 < 2 and 3 > 2"),
        ("I <3 you", "I <3 you"),
        ("", ""),
        ("<style>p {}</style>", ""),
    ],
)
def test_the_words_a_reader_sees(html, words):
    assert _html_text(html) == words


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
    ],
    ids=str.split("style comment script tag quote section value number hexadecimal second"),
)
def test_html_that_is_cut_off_or_odd_hides_no_words(html):
    assert "words" in _html_text(html)


@pytest.mark.parametrize(
    "piece",
    [
        "<a ", "<", "<!--", "<!-- --", "<style ", "<style>", "<script>", "</style", "</style ",
        '<a "', "<a '", "<a \"'", '<a ="', "<a b='", '<a "\' ', '"<a ', "&#", "&#1", "&", "&a",
        "\n", "<![", "<!--><style>", "<p", "</", "<?", '<a ">', "<a '\"<b \"'", " ", "-->",
    ],  # fmt: skip
)
def test_the_time_grows_with_the_size_alone(piece):
    html = piece * (400_000 // len(piece))
    start = time.process_time()
    _html_text(html)
    _html_text("<p>" + html + ">")
    assert time.process_time() - start < 5  # seconds, where a second one takes minutes
