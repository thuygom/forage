from __future__ import annotations

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from core.news_public import PUBLIC_SNIPPET_CHARS, original_image_url, public_news_response
from scripts import serve_crawl_dashboard as dashboard

BODY = "샘플코프 기사 본문 문장입니다. " * 80


def article() -> dict[str, object]:
    return {
        "title": "샘플코프 신사업 발표",
        "article_url": "https://www.etnews.com/20261109000001",
        "source": "전자신문",
        "snippet": "샘플코프가 신사업을 발표했다. " * 20,
        "published_at": "2026-11-09T09:00:00+09:00",
        "article_text_preview": BODY,
        "target_mention_contexts": ["샘플코프 기사 본문 문장입니다."],
        "content_verification": {"status": "verified", "reason": "title_and_body_match", "text_preview": BODY},
        "news_quality": {"value_status": "valuable", "decision_input": {"article": {
            "title": "샘플코프 신사업 발표", "snippet": "짧은 요약", "body_lead": BODY[:400],
            "mention_contexts": ["샘플코프 기사 본문 문장입니다."]}}},
        "thumb_urls": ["https://encrypted-tbn0.gstatic.com/images?q=tbn:abc", "https://img.etnews.com/a.jpg"],
        "primary_thumb_url": "https://encrypted-tbn0.gstatic.com/images?q=tbn:abc",
        "raw_payload_json": {
            "imageUrl": "https://encrypted-tbn0.gstatic.com/images?q=tbn:abc",
            "description": "네이버 검색 요약",
            "business_news_crawl": {"url": "https://www.etnews.com/20261109000001", "text_length": len(BODY),
                                    "text_preview": BODY, "raw_payload": {"markdown": BODY, "html": f"<p>{BODY}</p>"}},
        },
        "scores": {"identity_match_score": 0.9},
    }


def result() -> dict[str, object]:
    return {"schema_version": "noteapp_complete/v1", "count": 1, "items": [article()],
            "raw": {"explicit_url_crawl": {"result": {"url": "https://www.etnews.com/1", "text_preview": BODY}},
                    "business_news": {"success_count": 1}},
            "article_sentiment": {"status": "ok", "positive": 1}}


class PublicNewsResponseTest(unittest.TestCase):
    def test_article_leaves_only_as_title_snippet_link_and_original_thumbnail(self) -> None:
        source = result()
        public = public_news_response(source)
        item = public["items"][0]
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn("기사 본문 문장", dumped)
        for key in ("article_text_preview", "target_mention_contexts"):
            self.assertNotIn(key, item)
        self.assertEqual(item["content_verification"], {"status": "verified", "reason": "title_and_body_match"})
        self.assertEqual(item["news_quality"]["decision_input"]["article"], {"title": "샘플코프 신사업 발표", "snippet": "짧은 요약"})
        self.assertEqual(len(item["snippet"]), PUBLIC_SNIPPET_CHARS)
        self.assertEqual(item["thumb_urls"], ["https://img.etnews.com/a.jpg"])
        self.assertEqual(item["primary_thumb_url"], "https://img.etnews.com/a.jpg")
        self.assertNotIn("imageUrl", item["raw_payload_json"])
        self.assertEqual(item["raw_payload_json"]["business_news_crawl"],
                         {"url": "https://www.etnews.com/20261109000001", "text_length": len(BODY), "raw_payload": {}})
        self.assertEqual(public["raw"]["explicit_url_crawl"], {"result": {"url": "https://www.etnews.com/1"}})
        self.assertEqual(public["article_sentiment"], {"status": "ok", "positive": 1})
        self.assertEqual((item["title"], item["article_url"], item["source"], item["published_at"]),
                         ("샘플코프 신사업 발표", "https://www.etnews.com/20261109000001", "전자신문", "2026-11-09T09:00:00+09:00"))
        # Internal result (cache, Decisions input) keeps the body.
        self.assertEqual(source, result())

    def test_only_publisher_images_count_as_hotlinks(self) -> None:
        for url, expected in [("https://img.etnews.com/a.jpg", True), ("https://encrypted-tbn0.gstatic.com/x", False),
                              ("https://lh3.googleusercontent.com/x", False), ("https://tse1.mm.bing.net/th?id=1", False),
                              ("https://search.pstatic.net/common/?src=x", False), ("https://search1.kakaocdn.net/argon/x", False),
                              ("data:image/png;base64,AAAA", False), ("https://imgnews.pstatic.net/image/1.jpg", True), (None, False)]:
            with self.subTest(url=url):
                self.assertEqual(original_image_url(url), expected)

    def test_items_without_original_thumbnail_have_no_primary(self) -> None:
        item = {"title": "t", "thumb_urls": ["https://encrypted-tbn0.gstatic.com/x"], "primary_thumb_url": "https://encrypted-tbn0.gstatic.com/x"}
        public = public_news_response({"items": [item]})["items"][0]
        self.assertEqual((public["thumb_urls"], public["primary_thumb_url"]), ([], None))


class DummyHandler(dashboard.DashboardHandler):
    headers: dict[str, str] = {}

    def __init__(self) -> None:
        self.response = None
        self.status = None

    def send_json(self, payload: object, *, status: int = 200) -> None:
        self.response = payload
        self.status = status


class NewsHandlerBoundaryTest(unittest.TestCase):
    def test_news_endpoint_sends_public_copy_and_other_purposes_are_unchanged(self) -> None:
        internal = result()
        handler = DummyHandler()
        with patch.object(dashboard, "complete_news_with_analysis", return_value=internal), \
                patch.object(dashboard, "record_api_usage", return_value=None):
            handler.handle_noteapp_complete("/v1/complete/news", {"company": {"회사명": "샘플코프"}})
        self.assertEqual(handler.status, 200)
        self.assertNotIn("기사 본문 문장", json.dumps(handler.response, ensure_ascii=False))
        self.assertIn("article_text_preview", internal["items"][0])

        other = {"items": [{"title": "논문", "summary": BODY}]}
        handler = DummyHandler()
        with patch.object(dashboard, "complete_for_purpose", return_value=deepcopy(other)), \
                patch.object(dashboard, "record_api_usage", return_value=None):
            handler.handle_noteapp_complete("/v1/complete/publication", {"이름": "홍길동"})
        self.assertEqual(handler.response["items"], other["items"])


if __name__ == "__main__":
    unittest.main()
