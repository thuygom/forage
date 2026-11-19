from __future__ import annotations

import unittest

from core.noteapp_complete import finalize_complete_items


REFERENCE = {
    "person": {"이름": "한강", "직책": "대표"},
    "company": {"회사명": "예시회사", "학교": "한성대학교"},
}


class NoteAppCompleteIdentityMatrixTest(unittest.TestCase):
    def classify(self, purpose: str, item: dict[str, object]) -> str | None:
        result = {
            "purpose": purpose,
            "request": REFERENCE,
            "items": [{"scores": {"identity_match": {"score": 0.9}}, **item}],
        }

        finalize_complete_items(result)

        resolved = result["items"][0]
        self.assertEqual(
            resolved["scores"]["identity_match"]["identity_label"],
            resolved["identity_label"],
        )
        return resolved["identity_label"]

    def test_news_uses_same_evidence_segment(self) -> None:
        cases = (
            ("name_and_company", {"title": "예시회사 한강 대표 인터뷰"}, "A"),
            ("name_and_role", {"title": "한강 대표 인터뷰"}, "B"),
            ("company_only", {"title": "예시회사 신규 서비스"}, "C"),
            ("name_only", {"title": "한강 관련 도서 소개"}, "D"),
            (
                "name_and_company_split_across_fields",
                {"title": "한강 관련 인물 소개", "snippet": "예시회사 공지"},
                "D",
            ),
            ("unrelated", {"title": "다른 사람의 소식"}, None),
        )
        for case, item, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.classify("news", item), expected)

    def test_publication_requires_source_author_and_affiliation(self) -> None:
        cases = (
            (
                "naver_book_author_and_company",
                {
                    "author_role": "한강 저",
                    "raw_payload_json": {"author": "한강", "affiliation": "예시회사"},
                },
                "A",
            ),
            (
                "kci_authors_and_school",
                {
                    "raw_payload_json": {
                        "authors": [{"name": "한강"}],
                        "affiliations": ["한성대학교"],
                    }
                },
                "A",
            ),
            ("author_without_context", {"author_role": "한강 저"}, "D"),
            (
                "title_mentions_name_but_author_is_other_person",
                {
                    "title": "한강과 예시회사 연구",
                    "summary": "예시회사 연구 소개",
                    "raw_payload_json": {"author": "다른사람", "affiliation": "예시회사"},
                },
                None,
            ),
            (
                "author_with_other_affiliation",
                {"author_role": "한강 저", "raw_payload_json": {"affiliation": "다른회사"}},
                "D",
            ),
        )
        for case, item, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.classify("publication", item), expected)

    def test_award_requires_recipient_evidence(self) -> None:
        cases = (
            (
                "labelled_sanghun_row",
                {"description": "성명: 한강 | 소속: 예시회사 | 훈격: 대통령표창"},
                "A",
            ),
            (
                "structured_recipient_and_organization",
                {
                    "raw_payload_json": {
                        "recipient": {"name": "한강"},
                        "organization": "예시회사",
                    }
                },
                "A",
            ),
            ("name_in_description_only", {"description": "한강 예시회사 수상 기록"}, None),
            (
                "recipient_with_other_affiliation",
                {"description": "성명: 한강 | 소속: 다른회사 | 훈격: 장관표창"},
                "D",
            ),
            (
                "other_recipient_with_target_affiliation",
                {"raw_payload_json": {"awardee": "다른사람", "company": "예시회사"}},
                None,
            ),
        )
        for case, item, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.classify("award", item), expected)

    def test_social_requires_profile_or_channel_owner(self) -> None:
        cases = (
            (
                "linkedin_title_owner_and_company",
                {"platform": "LinkedIn", "title": "한강 - 예시회사 | LinkedIn"},
                "A",
            ),
            (
                "linkedin_structured_owner_and_company",
                {
                    "platform": "LinkedIn",
                    "title": "프로필",
                    "raw_payload_json": {"profileName": "한강", "currentCompany": "예시회사"},
                },
                "A",
            ),
            (
                "linkedin_actor_reversed_name_fields",
                {
                    "platform": "LinkedIn",
                    "title": "한강",
                    "raw_payload_json": {
                        "firstName": "강",
                        "lastName": "한",
                        "headline": "예시회사 대표",
                    },
                },
                "A",
            ),
            ("linkedin_name_only", {"platform": "LinkedIn", "title": "한강 프로필"}, "D"),
            (
                "youtube_channel_owner_and_description",
                {
                    "platform": "YouTube",
                    "title": "신제품 발표",
                    "raw_payload_json": {
                        "snippet": {
                            "channelTitle": "한강 공식 채널",
                            "description": "예시회사 신제품 발표",
                        }
                    },
                },
                "A",
            ),
            (
                "youtube_video_title_is_not_owner",
                {
                    "platform": "YouTube",
                    "title": "한강 예시회사 발표 영상",
                    "raw_payload_json": {"snippet": {"channelTitle": "다른사람 채널"}},
                },
                None,
            ),
            ("youtube_without_owner_metadata", {"platform": "YouTube", "title": "한강 발표 영상"}, "D"),
        )
        for case, item, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.classify("social", item), expected)

    def test_profile_requires_name_and_career_or_education_context(self) -> None:
        cases = (
            (
                "career_context",
                {"title": "한강 프로필", "career_history": ["예시회사 대표"]},
                "A",
            ),
            (
                "education_context",
                {"title": "한강 약력", "education": ["한성대학교 컴퓨터공학과"]},
                "A",
            ),
            ("name_with_other_company", {"title": "한강 프로필", "career_history": ["다른회사 대표"]}, "D"),
            (
                "crawl_profile_owner_and_context",
                {
                    "title": "회사 임원 프로필",
                    "raw_payload_json": {
                        "profile_crawl": {
                            "title": "한강 - 예시회사",
                            "text_preview": "현 예시회사 대표",
                        }
                    },
                },
                "A",
            ),
            ("other_profile", {"title": "다른사람 프로필", "career_history": ["예시회사 대표"]}, None),
        )
        for case, item, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.classify("profile", item), expected)


if __name__ == "__main__":
    unittest.main()
