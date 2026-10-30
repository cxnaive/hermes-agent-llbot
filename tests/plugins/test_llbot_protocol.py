"""OneBot chat targets and inbound protocol parsing."""

import pytest

from tests.gateway._plugin_adapter_loader import load_plugin_adapter

onebot = load_plugin_adapter("llbot").onebot


def test_chat_id_roundtrip():
    assert onebot.encode_chat_id("group", 123) == "group:123"
    assert onebot.encode_chat_id("private", 9) == "private:9"
    assert onebot.parse_chat_id("group:123") == ("group", 123)
    assert onebot.parse_chat_id("private:9") == ("private", 9)
    assert onebot.chat_id_to_chat_type("group:1") == "group"
    assert onebot.chat_id_to_chat_type("private:1") == "dm"


@pytest.mark.parametrize("bad", ["", "group:", "group:abc", "weird:1"])
def test_chat_id_malformed(bad):
    with pytest.raises(ValueError):
        onebot.parse_chat_id(bad)


def test_chat_id_bare_numeric_defaults_to_private():
    # Agents sometimes pass a raw QQ without "private:" — default to DM.
    # Group ids must stay explicitly "group:<id>" to avoid ambiguity.
    assert onebot.parse_chat_id("3883393282") == ("private", 3883393282)


# ── parse_message ───────────────────────────────────────────────────────


def test_parse_message_array_text_at_reply_media():
    msg = [
        {"type": "reply", "data": {"id": "77"}},
        {"type": "at", "data": {"qq": "111"}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "text", "data": {"text": "hello"}},
        {"type": "image", "data": {"file": "x.png", "url": "http://e/i.png"}},
        {"type": "record", "data": {"file": "v.amr"}},
        {"type": "file", "data": {"file": "d.pdf", "name": "doc.pdf"}},
    ]
    parsed = onebot.parse_message(msg, "111")
    assert parsed.mentioned_self is True
    assert parsed.mentioned_all is True
    assert parsed.reply_to_message_id == "77"
    # @self / @all are mention triggers and are stripped from the text body.
    assert parsed.text == "hello"
    assert len(parsed.images) == 1 and parsed.images[0]["url"] == "http://e/i.png"
    assert len(parsed.records) == 1
    assert len(parsed.files) == 1 and parsed.files[0]["name"] == "doc.pdf"


def test_parse_message_at_other_is_not_self():
    parsed = onebot.parse_message(
        [{"type": "at", "data": {"qq": "999"}}, {"type": "text", "data": {"text": "hi"}}],
        "111",
    )
    assert parsed.mentioned_self is False
    assert parsed.mentioned_all is False
    assert "hi" in parsed.text


def test_parse_message_cq_string():
    msg = "hi [CQ:at,qq=111] [CQ:at,qq=all] [CQ:image,file=x,url=http://e/i.png] end"
    parsed = onebot.parse_message(msg, "111")
    assert parsed.mentioned_self is True
    assert parsed.mentioned_all is True
    assert "hi" in parsed.text and "end" in parsed.text
    assert len(parsed.images) == 1 and parsed.images[0]["url"] == "http://e/i.png"


def test_parse_message_cq_reply():
    parsed = onebot.parse_message("[CQ:reply,id=55] answer", "1")
    assert parsed.reply_to_message_id == "55"
    assert "answer" in parsed.text


def test_parse_message_empty_and_non_list():
    assert onebot.parse_message(None, "1").text == ""
    assert onebot.parse_message([], "1").text == ""
    assert onebot.parse_message("plain text", "1").text == "plain text"


def test_best_file_ref_prefers_url():
    assert onebot.best_file_ref({"url": "http://e/x.png"}) == "http://e/x.png"
    assert onebot.best_file_ref({"base64": "AAAA"}) == "base64://AAAA"
    assert onebot.best_file_ref({"file": "abc.hash"}) == "abc.hash"
    assert onebot.best_file_ref({}) is None


# ── inbound dispatch ────────────────────────────────────────────────────


