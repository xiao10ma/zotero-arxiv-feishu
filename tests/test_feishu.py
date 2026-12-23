"""Tests for zotero_arxiv_daily.feishu: card rendering, chunking, signing, and webhook posting."""

import base64
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from omegaconf import open_dict

from tests.canned_responses import make_sample_paper
from zotero_arxiv_daily.feishu import (
    _post_feishu_payload,
    render_feishu_cards,
    send_feishu,
    sign_feishu_payload,
)


def test_render_feishu_cards_single_card():
    papers = [
        make_sample_paper(
            title="[CVPR 2026] Embodied World Model",
            authors=["Alice", "Bob"],
            score=8.12,
            tldr="提出了一种面向具身智能的世界模型。",
            affiliations=["MIT", "Stanford"],
        )
    ]
    cards = render_feishu_cards(
        papers,
        date_str="2026-12-14",
        papers_per_card=5,
        collection_note="Ebodied AI, Ebodied AI/**",
    )
    assert len(cards) == 1
    card = cards[0]
    assert card["msg_type"] == "interactive"
    assert "2026-12-14" in card["card"]["header"]["title"]["content"]
    assert "共 1 篇" in card["card"]["header"]["title"]["content"]
    body = card["card"]["elements"][0]["text"]["content"]
    assert "【CVPR 2026】 Embodied World Model" in body
    assert "8.12" in body
    assert "提出了一种面向具身智能的世界模型。" in body
    assert "MIT, Stanford" in body
    assert "Ebodied AI" in card["card"]["elements"][-1]["elements"][0]["content"]


def test_render_feishu_cards_splits_by_count():
    papers = [make_sample_paper(title=f"Paper {i}", score=7.0, tldr=f"Summary {i}") for i in range(12)]
    cards = render_feishu_cards(papers, date_str="2026-12-14", papers_per_card=5)
    assert len(cards) == 3
    assert "(1/3 · 共 12 篇)" in cards[0]["card"]["header"]["title"]["content"]
    assert "(2/3 · 共 12 篇)" in cards[1]["card"]["header"]["title"]["content"]
    assert "(3/3 · 共 12 篇)" in cards[2]["card"]["header"]["title"]["content"]


def test_render_feishu_cards_splits_by_byte_budget():
    papers = [
        make_sample_paper(title=f"Paper {i}", score=7.0, tldr="这是一段很长的中文摘要。" * 40)
        for i in range(4)
    ]
    cards = render_feishu_cards(papers, date_str="2026-12-14", papers_per_card=10, max_payload_bytes=2500)
    assert len(cards) > 1
    for card in cards:
        assert len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= 3000


def test_render_feishu_cards_empty():
    cards = render_feishu_cards([], date_str="2026-12-14", category_note="cs.RO / cs.CV")
    assert len(cards) == 1
    assert cards[0]["card"]["header"]["template"] == "grey"
    assert "今天没有新发布的 cs.RO / cs.CV 文章。" in cards[0]["card"]["elements"][0]["text"]["content"]


def test_render_feishu_cards_preserves_multiline_tldr():
    tldr = "- **动机**：现有方法泛化性差。\n- **做了什么**：提出新的分层策略框架。\n- **结果如何**：真机成功率提升 18%。"
    papers = [make_sample_paper(title="Paper 1", score=8.5, tldr=tldr)]
    cards = render_feishu_cards(papers, date_str="2026-12-14")
    body = cards[0]["card"]["elements"][0]["text"]["content"]
    assert "💡 **TL;DR**:\n- **动机**：现有方法泛化性差。\n- **做了什么**：提出新的分层策略框架。\n- **结果如何**：真机成功率提升 18%。" in body


def test_render_feishu_cards_with_keyword():
    papers = [make_sample_paper(title="Paper 1", score=7.0, tldr="TLDR")]
    cards = render_feishu_cards(papers, date_str="2026-12-14", keyword="arXiv")
    assert "[arXiv]" in cards[0]["card"]["header"]["title"]["content"]


def test_sign_feishu_payload():
    payload = {"msg_type": "interactive", "card": {}}
    signed = sign_feishu_payload(payload, "my-secret", timestamp=1700000000)
    expected = base64.b64encode(
        hmac.new(b"1700000000\nmy-secret", b"", digestmod=hashlib.sha256).digest()
    ).decode("utf-8")
    assert signed["timestamp"] == "1700000000"
    assert signed["sign"] == expected
    assert "sign" not in payload


def test_post_feishu_payload_rejects_invalid_url():
    with pytest.raises(ValueError, match="Invalid Feishu webhook URL"):
        _post_feishu_payload("https://example.com/hook/123", {"msg_type": "interactive"})


def test_send_feishu_posts_all_cards(config, monkeypatch):
    posted = []

    class FakeResponse:
        def __init__(self, body: dict):
            self._raw = json.dumps(body).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        def open(self, req, timeout=None):
            posted.append((req.full_url, json.loads(req.data.decode("utf-8")), timeout))
            return FakeResponse({"code": 0, "msg": "success"})

    monkeypatch.setattr("zotero_arxiv_daily.feishu.urllib.request.build_opener", lambda *a: FakeOpener())
    monkeypatch.setattr("zotero_arxiv_daily.feishu.time.sleep", lambda _: None)

    with open_dict(config):
        config.feishu.enabled = True
        config.feishu.webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/test-token"
        config.feishu.signing_secret = "secret-123"
        config.feishu.papers_per_card = 2

    papers = [make_sample_paper(title=f"Paper {i}", score=8.0 - i, tldr=f"TLDR {i}") for i in range(3)]
    count = send_feishu(config, papers)

    assert count == 2
    assert len(posted) == 2
    assert posted[0][0] == "https://open.feishu.cn/open-apis/bot/v2/hook/test-token"
    assert "sign" in posted[0][1]
    assert posted[0][1]["msg_type"] == "interactive"


def test_post_feishu_payload_raises_on_nonzero_code(monkeypatch):
    class FakeResponse:
        def read(self):
            return json.dumps({"code": 19024, "msg": "Key Words Not Found"}).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "zotero_arxiv_daily.feishu.urllib.request.build_opener",
        lambda *a: SimpleNamespace(open=lambda req, timeout=None: FakeResponse()),
    )

    with pytest.raises(RuntimeError, match="19024"):
        _post_feishu_payload(
            "https://open.feishu.cn/open-apis/bot/v2/hook/test-token",
            {"msg_type": "interactive"},
        )
