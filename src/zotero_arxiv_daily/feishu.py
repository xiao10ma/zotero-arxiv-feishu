"""Feishu (Lark) custom bot webhook renderer and sender."""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
from typing import Sequence

from loguru import logger
from omegaconf import DictConfig

from .protocol import Paper

ALLOWED_FEISHU_HOSTS = ("open.feishu.cn", "open.larksuite.com")
DEFAULT_PAPERS_PER_CARD = 5
DEFAULT_MAX_PAYLOAD_BYTES = 24_000
DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_CHUNK_DELAY_SECONDS = 0.5


def _sanitize_link_text(text: str) -> str:
    """Escape characters that can break lark_md [title](url) links."""
    cleaned = " ".join(str(text).split())
    return cleaned.replace("[", "【").replace("]", "】")


def _format_authors(authors: Sequence[str]) -> str:
    author_list = [str(a).strip() for a in authors if str(a).strip()]
    if not author_list:
        return "Unknown Authors"
    if len(author_list) <= 5:
        return ", ".join(author_list)
    return ", ".join(author_list[:3] + ["..."] + author_list[-2:])


def _format_affiliations(affiliations: Sequence[str] | None) -> str:
    if not affiliations:
        return "Unknown Affiliation"
    items = [str(a).strip() for a in affiliations if str(a).strip()]
    if not items:
        return "Unknown Affiliation"
    if len(items) > 5:
        return ", ".join(items[:5]) + ", ..."
    return ", ".join(items)


def _format_paper_element(index: int, paper: Paper) -> dict:
    title = _sanitize_link_text(paper.title or "Untitled")
    if paper.url:
        title_line = f"**{index}. [{title}]({paper.url})**"
    else:
        title_line = f"**{index}. {title}**"

    score_str = f"{paper.score:.2f}" if paper.score is not None else "N/A"
    meta_parts = [f"⭐ 相关性: **{score_str}**"]
    if paper.source:
        meta_parts.append(f"🏷️ {paper.source}")
    if paper.pdf_url:
        meta_parts.append(f"📄 [PDF]({paper.pdf_url})")
    meta_line = "  |  ".join(meta_parts)

    authors_line = f"👤 {_format_authors(paper.authors)}"
    aff_line = f"🏛️ *{_format_affiliations(paper.affiliations)}*"

    tldr_raw = paper.tldr or paper.abstract or "暂无摘要"
    tldr_lines = [" ".join(line.split()) for line in str(tldr_raw).strip().splitlines() if line.strip()]
    tldr_clean = "\n".join(tldr_lines) if tldr_lines else "暂无摘要"
    if len(tldr_clean) > 1200:
        tldr_clean = tldr_clean[:1197] + "..."
    if "\n" in tldr_clean:
        tldr_line = f"💡 **TL;DR**:\n{tldr_clean}"
    else:
        tldr_line = f"💡 **TL;DR**: {tldr_clean}"

    content = "\n".join([title_line, meta_line, authors_line, aff_line, tldr_line])
    return {
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": content,
        },
    }


def _build_card_payload(
    title: str,
    elements: list[dict],
    note_text: str,
    template: str = "indigo",
) -> dict:
    card_elements = list(elements)
    if note_text:
        card_elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": note_text}],
            }
        )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {
                "wide_screen_mode": True,
                "enable_forward": True,
            },
            "header": {
                "template": template,
                "title": {
                    "tag": "plain_text",
                    "content": title,
                },
            },
            "elements": card_elements,
        },
    }


def _payload_size_bytes(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def render_feishu_cards(
    papers: Sequence[Paper],
    *,
    date_str: str | None = None,
    papers_per_card: int = DEFAULT_PAPERS_PER_CARD,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
    keyword: str | None = None,
    collection_note: str | None = None,
    category_note: str | None = None,
) -> list[dict]:
    """Render papers into one or more Feishu interactive card payloads.

    Automatically splits into multiple cards according to ``papers_per_card``
    and ``max_payload_bytes`` so no card exceeds Feishu webhook payload limits.
    """
    if date_str is None:
        tz_cn = datetime.timezone(datetime.timedelta(hours=8))
        date_str = datetime.datetime.now(tz_cn).strftime("%Y-%m-%d")

    papers_per_card = max(1, int(papers_per_card or DEFAULT_PAPERS_PER_CARD))
    keyword_prefix = f"[{keyword}] " if keyword else ""

    note_parts = ["Zotero-arXiv-Daily"]
    if collection_note:
        note_parts.append(f"Zotero 分类: {collection_note}")
    if keyword and keyword not in " ".join(note_parts):
        note_parts.append(keyword)
    note_text = " · ".join(note_parts)

    if not papers:
        empty_msg = (
            f"今天没有新发布的 {category_note} 文章。"
            if category_note
            else "今天没有新发布的文章。"
        )
        empty_el = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": empty_msg,
                },
            }
        ]
        return [
            _build_card_payload(
                title=f"{keyword_prefix}📚 Daily arXiv · {date_str}",
                elements=empty_el,
                note_text=note_text,
                template="grey",
            )
        ]

    # Group papers into chunks respecting both papers_per_card and byte budget
    indexed_papers = list(enumerate(papers, start=1))
    chunks: list[list[tuple[int, Paper]]] = []
    current_chunk: list[tuple[int, Paper]] = []

    def _chunk_elements(chunk: list[tuple[int, Paper]]) -> list[dict]:
        els: list[dict] = []
        for idx_in_chunk, (rank, paper) in enumerate(chunk):
            if idx_in_chunk > 0:
                els.append({"tag": "hr"})
            els.append(_format_paper_element(rank, paper))
        return els

    placeholder_title = f"{keyword_prefix}📚 Daily arXiv · {date_str} (99/99 · 共 {len(papers)} 篇)"
    for item in indexed_papers:
        candidate = current_chunk + [item]
        candidate_payload = _build_card_payload(
            title=placeholder_title,
            elements=_chunk_elements(candidate),
            note_text=note_text,
        )
        exceeds_count = len(candidate) > papers_per_card
        exceeds_size = _payload_size_bytes(candidate_payload) > max_payload_bytes and len(current_chunk) > 0
        if current_chunk and (exceeds_count or exceeds_size):
            chunks.append(current_chunk)
            current_chunk = [item]
        else:
            current_chunk = candidate

    if current_chunk:
        chunks.append(current_chunk)

    total_chunks = len(chunks)
    total_papers = len(papers)
    cards: list[dict] = []
    for chunk_idx, chunk in enumerate(chunks, start=1):
        if total_chunks == 1:
            header_title = f"{keyword_prefix}📚 Daily arXiv · {date_str} (共 {total_papers} 篇)"
        else:
            header_title = (
                f"{keyword_prefix}📚 Daily arXiv · {date_str} "
                f"({chunk_idx}/{total_chunks} · 共 {total_papers} 篇)"
            )
        cards.append(
            _build_card_payload(
                title=header_title,
                elements=_chunk_elements(chunk),
                note_text=note_text,
            )
        )
    return cards


def sign_feishu_payload(payload: dict, signing_secret: str, timestamp: int | None = None) -> dict:
    """Attach Feishu webhook HMAC-SHA256 signature fields to a payload copy."""
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    string_to_sign = f"{ts}\n{signing_secret}".encode("utf-8")
    hmac_code = hmac.new(string_to_sign, b"", digestmod=hashlib.sha256).digest()
    sign = base64.b64encode(hmac_code).decode("utf-8")
    signed = dict(payload)
    signed["timestamp"] = ts
    signed["sign"] = sign
    return signed


def _validate_webhook_url(webhook_url: str) -> None:
    parsed = urllib.parse.urlparse(webhook_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ALLOWED_FEISHU_HOSTS
        or not parsed.path.startswith("/open-apis/bot/v2/hook/")
        or parsed.username
    ):
        raise ValueError(
            "Invalid Feishu webhook URL. Expected https://open.feishu.cn/open-apis/bot/v2/hook/<token> "
            "or https://open.larksuite.com/open-apis/bot/v2/hook/<token>."
        )


def _post_feishu_payload(
    webhook_url: str,
    payload: dict,
    *,
    signing_secret: str | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    _validate_webhook_url(webhook_url)
    body_payload = sign_feishu_payload(payload, signing_secret) if signing_secret else payload
    data = json.dumps(body_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    # Connect directly to Feishu without inheriting system proxies.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout_seconds) as resp:
        result = json.loads(resp.read().decode("utf-8"))

    code = result.get("code", result.get("StatusCode"))
    if code != 0:
        msg = result.get("msg", result.get("StatusMessage", ""))
        raise RuntimeError(f"Feishu webhook returned error code={code}, msg={msg}")
    return result


def send_feishu(config: DictConfig, papers: Sequence[Paper]) -> int:
    """Render and send paper recommendations to Feishu webhook.

    Returns the number of cards sent.
    """
    feishu_cfg = config.feishu
    webhook_url = feishu_cfg.get("webhook_url")
    if not webhook_url:
        raise ValueError("feishu.webhook_url must be set when feishu.enabled is true.")

    signing_secret = feishu_cfg.get("signing_secret") or None
    keyword = feishu_cfg.get("keyword") or None
    papers_per_card = feishu_cfg.get("papers_per_card", DEFAULT_PAPERS_PER_CARD)
    timeout_seconds = int(feishu_cfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))

    include_path = config.zotero.get("include_path")
    collection_note = ", ".join(include_path) if include_path else None

    arxiv_categories = None
    if config.get("source") and config.source.get("arxiv"):
        arxiv_categories = config.source.arxiv.get("category")
    category_note = " / ".join(arxiv_categories) if arxiv_categories else None

    cards = render_feishu_cards(
        papers,
        papers_per_card=papers_per_card,
        keyword=keyword,
        collection_note=collection_note,
        category_note=category_note,
    )

    for idx, card in enumerate(cards, start=1):
        logger.info(f"Sending Feishu card {idx}/{len(cards)}...")
        _post_feishu_payload(
            webhook_url,
            card,
            signing_secret=signing_secret,
            timeout_seconds=timeout_seconds,
        )
        if idx < len(cards):
            time.sleep(DEFAULT_CHUNK_DELAY_SECONDS)

    return len(cards)
