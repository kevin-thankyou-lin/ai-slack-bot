from claude_slack_bot.utils.markdown import gfm_to_mrkdwn


def test_bold_converted() -> None:
    assert gfm_to_mrkdwn("**bold** text") == "*bold* text"


def test_header_converted() -> None:
    assert gfm_to_mrkdwn("## Results\nbody") == "*Results*\nbody"


def test_link_converted() -> None:
    assert gfm_to_mrkdwn("see [docs](https://example.com/x)") == "see <https://example.com/x|docs>"


def test_strikethrough_converted() -> None:
    assert gfm_to_mrkdwn("~~old~~ new") == "~old~ new"


def test_code_block_untouched() -> None:
    text = "before\n```python\n# not a header\n**not bold**\n```\nafter **bold**"
    out = gfm_to_mrkdwn(text)
    assert "# not a header" in out
    assert "**not bold**" in out
    assert out.endswith("after *bold*")


def test_inline_code_untouched() -> None:
    assert gfm_to_mrkdwn("run `**cmd**` now") == "run `**cmd**` now"


def test_double_backtick_span_converted() -> None:
    assert gfm_to_mrkdwn("use ``config.py`` here") == "use `config.py` here"


def test_slack_mrkdwn_passthrough() -> None:
    text = "*already bold* and <https://example.com|link> and <@U123>"
    assert gfm_to_mrkdwn(text) == text


def test_unterminated_fence_untouched() -> None:
    text = "intro\n```\n**partial code"
    assert gfm_to_mrkdwn(text) == text
