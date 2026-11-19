from __future__ import annotations

import importlib.util
import json
import re
import unittest
from pathlib import Path


def load_dashboard_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "serve_crawl_dashboard.py"
    spec = importlib.util.spec_from_file_location("serve_crawl_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class NoteAppCompleteDocsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dashboard = load_dashboard_module()

    def test_docs_expose_noteapp_complete_endpoints(self) -> None:
        html = self.dashboard.DOCS_HTML

        self.assertIn("NoteApp Complete API", html)
        self.assertIn("NoteApp용 목적별 완성형 엔드포인트입니다.", html)
        self.assertIn("일곱 엔드포인트는 모두 JSON 입력을 사용합니다.", html)
        self.assertIn("응답은 동기 집계 방식으로 동작하므로", html)
        self.assertIn("<code>response_mode</code>, <code>completion_status</code>, <code>subtasks</code>", html)
        self.assertIn("<code>scores</code> 및 <code>raw_payload_json</code>", html)
        self.assertIn("Request body", html)
        self.assertIn("Response shape", html)
        self.assertNotIn('/v1/complete/{news|publication|award|social|profile}', html)
        self.assertIn(
            'curl --noproxy \'*\' -sS -X POST "http://127.0.0.1:9101/v1/complete/news"',
            html,
        )
        for endpoint in (
            "/v1/complete/exchange-rate",
            "/v1/complete/news",
            "/v1/complete/publication",
            "/v1/complete/award",
            "/v1/complete/social",
            "/v1/complete/profile",
            "/v1/complete/company-homepage",
        ):
            self.assertIn(endpoint, html)
            self.assertIn(f'<div class="endpoint-line"><span class="method">POST</span><code>{endpoint}</code></div>', html)
        for purpose in ("exchange-rate", "news", "publication", "award", "social", "profile", "company-homepage"):
            self.assertIn(f'"purpose": "{purpose}"', html)
        self.assertIn("한국수출입은행 일환율 기준값", html)
        for description in (
            "대표자명이 있으면 회사명·대표자명, 없으면 회사명으로 Naver News를 먼저 검색합니다.",
            "저서 및 논문 범주를 함께 조회하여 책, 논문, 학술자료 후보를 수집하고",
            "상훈·수상 이력과 기관 단서를 함께 조회하여",
            "LinkedIn 후보만 검색하여",
            "네이버 인물검색 결과 페이지를 로컬 브라우저 우선으로 수집하여 학력, 경력, 약력 필드를 추출합니다.",
            "회사 공식 홈페이지를 별도로",
        ):
            self.assertIn(description, html)
        self.assertIn('"이름": "홍길동"', html)
        self.assertIn('"회사명": "예시회사"', html)
        self.assertIn('"scores": {"workflow_score": 0.91, "identity_match_score": 0.9}', html)
        self.assertIn('"scores": {"confidence": 0.7}', html)
        self.assertIn('"identity_label": "A"', html)
        self.assertIn('"thumb_urls": []', html)
        self.assertNotIn("/v1/complete/code-inspect", html)



if __name__ == "__main__":
    unittest.main()
