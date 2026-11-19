import unittest

from core.news_scope import academic_news_scope, public_news_person


class NewsScopeTest(unittest.TestCase):
    def test_only_explicit_institutions_change_the_company_scope(self):
        for company in ({'회사명': '서울대학교'}, {'회사명': 'Example University'},
                        {'회사명': '서울대'}, {'회사명': 'KAIST'}, {'회사명': '카이스트'},
                        {'회사명': '한국과학기술원'}, {'회사명': 'MIT', '홈페이지': 'https://mit.edu'},
                        {'회사명': '교명약칭', '홈페이지': 'https://www.example.ac.kr'},
                        {'회사명': '한국전자통신연구원'}, {'회사명': '국가재료연구소'},
                        {'회사명': '미래기관', '업종': '연구계'}):
            with self.subTest(company=company):
                self.assertEqual(academic_news_scope(company, {}), {'scope': 'academic_research', 'person': {}})
        for company in ({'회사명': '가온테크', '학교': '서울대학교'}, {'회사명': '삼성서비스센터'},
                        {'회사명': '김민준연구소(주)'}, {'회사명': '부품제조', '업종': '연구개발업'},
                        {'회사명': 'Acme Inc', '업종': 'research'}):
            with self.subTest(company=company):
                self.assertEqual(academic_news_scope(company, {'직책': '연구원', '부서': '소재연구소'}), {})

    def test_business_legal_forms_keep_research_companies_on_industry_path(self):
        from core.noteapp_complete import news_company_identity, news_search_queries
        from core.news_quality import _public_news_target
        for name in ('Acme Research Institute LLC', 'Acme Research Institute Corp.',
                     'Acme Research Institute GmbH', '유한회사 김민준연구소',
                     '유한책임회사 김민준연구소', '( 유 ) 김민준연구소', '（주）김민준연구소'):
            with self.subTest(name=name):
                company = {'회사명': name, '업종': '제조업'}
                person = {'이름': '홍길동', '직책': '연구원', '부서': '총무팀'}
                self.assertEqual(academic_news_scope(company, person), {})
                self.assertNotIn('scope', _public_news_target({'company': news_company_identity(company), 'person': person}))
                self.assertTrue(all('홍길동' not in q for q in news_search_queries({'company': company, 'person': person}, provider='naver_news')))
        self.assertEqual(academic_news_scope({'회사명': '재단법인 국가재료연구소'}, {})['scope'], 'academic_research')

    def test_public_person_excludes_contacts_and_malformed_fields_and_bounds_text(self):
        self.assertEqual(public_news_person({'이름': ' 김민준 ', '영문명': [], '직책': '교수',
            '부서': '연구실' * 300, '이메일': 'private@example.com', '전화번호': 'private'}),
            {'이름': '김민준', '직책': '교수', '부서': ('연구실' * 300)[:500]})
        self.assertEqual(public_news_person(None), {})
