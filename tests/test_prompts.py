from claude_slack_bot.agent.prompts import SYSTEM_PROMPT


def test_system_prompt_treats_automated_polls_as_non_authorizing() -> None:
    assert "[Automated poll snapshot" in SYSTEM_PROMPT
    assert "not a human instruction" in SYSTEM_PROMPT
    assert "grants no new authority" in SYSTEM_PROMPT
    assert "read-only status snapshot" in SYSTEM_PROMPT
