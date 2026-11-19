import json
import unittest
from datetime import datetime, timezone

from core.publisher_company_pool import (SEARCH_ADAPTERS, SNIPPET_CHARS, company_pool, parse_search_page,
                                         pool_ranked_list, rrf, search_url)

NOW = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
ND_PAGE = '''<html><body><nav><a href="/news/articleView.html?idxno=9">메뉴에 걸린 인기 기사 제목입니다</a></nav>
<div class="side"><a href="/news/articleView.html?idxno=8">사이드바 많이 본 기사 가온테크 제목</a></div>
<section id="section-list"><ul>
<li><h4 class="titles"><a href="/news/articleView.html?idxno=101">가온테크, 제조 AI 플랫폼 출시</a></h4>
 <p class="lead"><a href="/news/articleView.html?idxno=101">가온테크가 제조 현장용 AI 플랫폼을 공개했다. 고객사 설비 데이터를 분석한다.</a></p>
 <span class="byline"><em>김기자</em><em>2026.11.09 15:40</em></span></li>
<li><h4 class="titles"><a href="/news/articleView.html?idxno=102">코스피 마감 시황</a></h4>
 <p class="lead">대형주가 약세였다.</p><span class="byline"><em>2026.11.09 15:30</em></span></li>
<li><h4 class="titles"><a href="/news/articleView.html?idxno=103">가온테크 대표 인터뷰 "데이터가 경쟁력"</a></h4>
 <span class="byline"><em>2026-11-01</em></span></li>
</ul></section><aside><a href="https://other.example/news/articleView.html?idxno=5">다른 사이트로 가는 기사 링크입니다</a></aside></body></html>'''


class SearchPageTest(unittest.TestCase):
    def test_ndsoft_results_keep_order_dates_and_short_snippets(self):
        adapter = SEARCH_ADAPTERS['hansbiz']
        rows = parse_search_page(adapter, ND_PAGE, 'https://www.hansbiz.co.kr/news/articleList.html')
        self.assertEqual([r['url'].rsplit('=', 1)[1] for r in rows], ['101', '102', '103'])
        first = rows[0]
        self.assertEqual(first['title'], '가온테크, 제조 AI 플랫폼 출시')
        self.assertEqual(first['published_at'], '2026-11-09T15:40:00+09:00')
        self.assertEqual(rows[2]['published_at'], '2026-11-01T00:00:00+09:00')
        self.assertLessEqual(len(first['snippet']), SNIPPET_CHARS)
        self.assertTrue(all(r['source'] == '한스경제' for r in rows))

    def test_title_inside_a_wrapping_link_is_preferred(self):
        page = ('<ul><li><a href="https://zdnet.co.kr/view/?no=7"><h3>가온테크, 신제품 공개</h3><p>가온테크가 오늘 신제품을 공개했다는 요약 문장</p></a>'
                '<span>2026.11.08 10:00</span></li></ul>')
        rows = parse_search_page(SEARCH_ADAPTERS['zdnet'], page, 'https://search.zdnet.co.kr/')
        self.assertEqual(rows[0]['title'], '가온테크, 신제품 공개')

    def test_wordpress_json_results(self):
        body = json.dumps([{'link': 'https://www.venturesquare.net/1001', 'date': '2026-11-06T18:41:42',
                            'title': {'rendered': '가온테크, 시리즈A &#8216;투자&#8217; 유치'}, 'excerpt': {'rendered': '<p>가온테크가 투자를 받았다</p>'}},
                           {'link': 'https://evil.example/1', 'date': '2026-11-06T18:41:42', 'title': {'rendered': 'x'}}])
        rows = parse_search_page(SEARCH_ADAPTERS['venturesquare'], body, 'https://www.venturesquare.net/')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['title'], '가온테크, 시리즈A ‘투자’ 유치')
        self.assertEqual(rows[0]['published_at'], '2026-11-06T18:41:00+09:00')

    def test_search_url_encodes_company(self):
        self.assertTrue(search_url(SEARCH_ADAPTERS['zdnet'], '마음AI').endswith('kwd=%EB%A7%88%EC%9D%8CAI'))


class PoolAndFusionTest(unittest.TestCase):
    def per_publisher(self):
        page = parse_search_page(SEARCH_ADAPTERS['hansbiz'], ND_PAGE, 'https://www.hansbiz.co.kr/')
        rss = [{'source': '전자신문', 'title': '가온테크, 반도체 장비사와 협력', 'snippet': '가온테크가 협력한다', 'published_at': '2026-11-09T12:00:00+09:00',
                'url': 'https://www.etnews.com/202611090001', 'method': 'rss'},
               {'source': '전자신문', 'title': '가온테크, 제조 AI 플랫폼 출시', 'snippet': '중복 전재', 'published_at': '2026-11-09T15:41:00+09:00',
                'url': 'https://www.hansbiz.co.kr/news/articleView.html?idxno=101', 'method': 'rss'}]
        return {'한스경제': page, '전자신문': rss}

    def test_company_pool_filters_identity_and_dedupes_across_publishers(self):
        pool = company_pool(['가온테크'], self.per_publisher(), now=NOW)
        self.assertEqual([r['url'][-3:] for r in pool['한스경제']], ['101', '103'])
        self.assertEqual([r['url'][-4:] for r in pool['전자신문']], ['0001'])
        self.assertEqual(company_pool([], self.per_publisher(), now=NOW), {})
        self.assertNotIn('한스경제', company_pool(['가온테크'], self.per_publisher(), now=NOW, include_restricted=False,
                                                 restricted={'한스경제'}))

    def test_pool_list_round_robins_by_publisher_freshness(self):
        pool = company_pool(['가온테크'], self.per_publisher(), now=NOW)
        ranked = pool_ranked_list(pool)
        self.assertEqual([r['source'] for r in ranked], ['한스경제', '전자신문', '한스경제'])

    def test_rrf_fuses_shared_urls_and_respects_weights(self):
        serper = [{'url': 'https://www.etnews.com/202611090001?utm_source=x', 'title': 'S1'}, {'url': 'https://serper.only/1', 'title': 'S2'}]
        pool = [{'url': 'https://www.hansbiz.co.kr/a', 'title': 'P1'}, {'url': 'https://www.etnews.com/202611090001', 'title': 'P2'}]
        fused = rrf({'serper': serper, 'pool': pool})
        self.assertEqual(fused[0]['title'], 'S1')
        self.assertEqual(fused[0]['rrf_ranks'], {'serper': 1, 'pool': 2})
        self.assertAlmostEqual(fused[0]['rrf_score'], 1 / 61 + 1 / 62, places=6)
        self.assertEqual(len(fused), 3)
        heavy = rrf({'serper': serper, 'pool': pool}, weights={'pool': 3.0})
        self.assertEqual(heavy[1]['title'], 'P1')


if __name__ == '__main__':
    unittest.main()
