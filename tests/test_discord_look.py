"""How Packet Slapper's Discord posts look: name, logo, symbols, grade dot and plan bars."""
import json
import logging

import pytest

from conftest import FAKE_RESULT, load_plugin

ps = load_plugin()


def dressed(payload):
    return ps._dress_for_discord(payload)


def result_embed(**summary):
    s = ps._summarize_result(FAKE_RESULT, "UTC")
    s.update(summary)
    return dressed(ps._discord_embed(s))


def test_posts_go_out_as_packet_slapper_with_the_logo():
    body = result_embed()
    assert body["username"] == "Packet Slapper" and body["avatar_url"] == ps._LOGO_URL
    e = body["embeds"][0]
    assert e["author"] == {"name": "Packet Slapper", "icon_url": ps._LOGO_URL}
    assert e["thumbnail"] == {"url": ps._LOGO_URL}
    assert e["footer"]["icon_url"] == ps._LOGO_URL


def test_footer_shows_version_and_server_and_discord_shows_the_time():
    e = result_embed()["embeds"][0]
    version = ps._MANIFEST["version"]
    assert e["footer"]["text"].startswith(f"Packet Slapper {version} · ")
    assert "Example" in e["footer"]["text"]
    assert e["timestamp"].startswith(FAKE_RESULT["timestamp"][:19])
    assert e["title"] == "Speedtest result"


def test_result_card_uses_text_symbols_not_emoji():
    e = result_embed()["embeds"][0]
    text = json.dumps(e, ensure_ascii=False)
    for emoji in ("⬇", "⬆", "⏱", "〰", "📦", "⏳", "🚦", "📍", "🌐", "🔄", "🔗"):
        assert emoji not in text
    assert [f["name"].split("\u2002")[0] for f in e["fields"]][:5] == ["↓", "↑", "◷", "∿", "⊘"]
    loaded = next(f for f in e["fields"] if "Loaded ping" in f["name"])
    assert loaded["value"].startswith("↓ ") and "↑ " in loaded["value"]


def test_plain_posts_get_plain_arrows_too():
    body = dressed("**Packet Slapper speedtest**\n> Loaded latency: ⬇ 45 ms / ⬆ 120 ms")
    assert body["content"].endswith("↓ 45 ms / ↑ 120 ms") and body["username"] == "Packet Slapper"


@pytest.mark.parametrize("grade,dot", [("A+", "🟢"), ("A", "🟢"), ("B", "🟢"), ("C", "🟡"), ("D", "🔴"), ("F", "🔴")])
def test_grade_dot(grade, dot):
    assert ps._grade_dot(grade) == dot


@pytest.mark.parametrize("pct,bar", [(0, "▱" * 10), (51, "▰" * 5 + "▱" * 5), (91, "▰" * 9 + "▱"),
                                     (100, "▰" * 10), (108, "▰" * 10)])
def test_plan_bar(pct, bar):
    assert ps._plan_bar(pct) == bar


def test_every_kind_of_post_is_dressed():
    for payload in (ps._discord_test_payload("embed"), ps._discord_error_payload("boom", "embed"),
                    ps._discord_servers_payload([{"id": 1, "name": "A", "location": "X"}], None, "embed")):
        e = dressed(payload)["embeds"][0]
        assert e["footer"]["text"].startswith("Packet Slapper") and e["thumbnail"]["url"] == ps._LOGO_URL
        assert "timestamp" in e


def test_post_to_discord_sends_the_dressed_post(monkeypatch):
    sent = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode("utf-8")))
        return Response()
    monkeypatch.setattr(ps.urllib.request, "urlopen", urlopen)
    assert ps._post_to_discord("https://discord.example/hook", ps._discord_test_payload("embed"), logging.getLogger("t")) is True
    assert sent[0]["username"] == "Packet Slapper" and sent[0]["embeds"][0]["title"] == "✅ Test message"


def test_dressing_leaves_the_original_payload_alone():
    payload = ps._discord_test_payload("embed")
    before = json.dumps(payload)
    dressed(payload)
    assert json.dumps(payload) == before


def test_long_plain_posts_fit_discords_limit():
    lines = [f"> Line {i}: <https://www.speedtest.net/result/c/{i:04d}>" + "x" * 40 for i in range(60)]
    content = ps._dress_for_discord("\n".join(lines))["content"]
    assert len(content) <= 2000
    assert content.endswith("\n\u2026")
    assert all(line.endswith("x" * 40) for line in content.split("\n")[:-1])  # only whole lines kept


def test_short_posts_are_untouched():
    assert ps._dress_for_discord("hello")["content"] == "hello"
    assert len(ps._dress_for_discord("y" * 2500)["content"]) == 2000  # one long line: cut the usual way
