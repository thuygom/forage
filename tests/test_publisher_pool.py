from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from news_value_fixtures import approved_batch
from core import noteapp_complete as news
from core import publisher_pool as pool
from core.crawl_health import CRAWL_HEALTH
from core.schema import EvidenceRecord

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
FEED_KEY = 'etnews'
FEED = pool.SOURCES[FEED_KEY]


def rss(*items):
    body = ''.join(f'<item><title>{title}</title><link>https://www.etnews.com/{idx}</link>'
                   f'<pubDate>{date}</pubDate><description>{title} 요약</description></item>'
                   for idx, (title, date) in enumerate(items, 1))
    return f'<?xml version="1.0" encoding="UTF-8"?><rss><channel>{body}</channel></rss>'.encode()


class RobotsTest(unittest.TestCase):
    def test_wildcards_longest_match_and_agent_group(self):
        rules = pool.parse_robots('User-agent: *\nDisallow: /*?sc_word=\nAllow: /news/articleList.html?sc_word=$\n'
                                  'Disallow: /admin\n\nUser-agent: other-bot\nDisallow: /\n')
        self.assertFalse(pool.robots_allows(rules, 'https://x.example/news/articleList.html?sc_word=a'))
        self.assertTrue(pool.robots_allows(rules, 'https://x.example/news/articleList.html?sc_word='))
        self.assertFalse(pool.robots_allows(rules, 'https://x.example/admin/page'))
        self.assertTrue(pool.robots_allows(rules, 'https://x.example/rss/allArticle.xml'))
        mine = pool.parse_robots('User-agent: web-search-agent\nDisallow: /rss\n\nUser-agent: *\nDisallow: /\n', 'web-search-agent')
        self.assertFalse(pool.robots_allows(mine, 'https://x.example/rss/a.xml'))
        self.assertTrue(pool.robots_allows(mine, 'https://x.example/news'))

    def test_missing_file_allows_and_server_error_waits(self):
        answers = {'https://a.example/robots.txt': (404, ''), 'https://b.example/robots.txt': (503, '')}
        calls = []
        cache = pool.RobotsCache(fetch=lambda url, timeout: calls.append(url) or answers[url])
        self.assertTrue(cache.allowed('https://a.example/rss.xml'))
        self.assertFalse(cache.allowed('https://b.example/rss.xml'))
        cache.allowed('https://a.example/other')
        self.assertEqual(calls.count('https://a.example/robots.txt'), 1)


class StoreAndPollerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = pool.PublisherPoolStore(Path(temp.name) / 'pool.sqlite3')
        self.robots = pool.RobotsCache(fetch=lambda url, timeout: (404, ''))
        CRAWL_HEALTH.reset()
        self.addCleanup(CRAWL_HEALTH.reset)
        self.clock = NOW.timestamp()

    def poller(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return pool.FeedPoller(self.store, robots=self.robots, client=client, clock=lambda: self.clock)

    def test_feed_items_are_stored_matched_and_conditional_get_is_used(self):
        seen_headers = []

        def handler(request):
            seen_headers.append(request.headers.get('if-none-match'))
            if request.headers.get('if-none-match') == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={'etag': '"v1"'}, content=rss(
                ('가온테크, 제조 AI 플랫폼 출시', 'Mon, 10 Nov 2026 10:00:00 +0900'),
                ('코스피 마감 시황', 'Mon, 10 Nov 2026 06:00:00 +0900')))

        poller = self.poller(handler)
        self.assertEqual(poller.poll(FEED_KEY), 'ok')
        state = self.store.feed_states()[FEED_KEY]
        self.assertEqual(state['interval'], 4 * 3600 / 3)
        self.assertEqual(poller.poll(FEED_KEY), 'not_modified')
        self.assertEqual(seen_headers, [None, '"v1"'])
        rows = self.store.match(['가온테크'], since=NOW - timedelta(days=1))
        self.assertEqual([r['title'] for r in rows], ['가온테크, 제조 AI 플랫폼 출시'])
        self.assertEqual(rows[0]['publisher'], FEED.name)
        self.assertEqual(self.store.match(['가온테크'], since=NOW - timedelta(days=1), grades=('C',)), [])
        self.assertEqual(self.store.match(['%'], since=NOW - timedelta(days=1)), [])
        self.store.prune(now=NOW.timestamp() + 30 * 86400, days=14)
        self.assertEqual(self.store.stats()['items'], 0)

    def test_blocked_feed_backs_off_and_rests_the_host(self):
        poller = self.poller(lambda request: httpx.Response(429))
        self.assertEqual(poller.poll(FEED_KEY), 'http_429')
        self.assertEqual(poller.poll(FEED_KEY), 'http_429')
        self.assertEqual(poller.poll(FEED_KEY), 'resting')
        self.assertEqual(self.store.feed_states()[FEED_KEY]['errors'], 2)

    def test_robots_disallowed_feed_is_not_fetched(self):
        self.robots = pool.RobotsCache(fetch=lambda url, timeout: (200, 'User-agent: *\nDisallow: /\n'))
        poller = self.poller(lambda request: self.fail('fetched a disallowed feed'))
        self.assertEqual(poller.poll(FEED_KEY), 'robots_disallowed')

    def test_interval_follows_the_feed_window(self):
        rows = [{'published_at': (NOW - timedelta(hours=h)).isoformat()} for h in (0, 9)]
        self.assertEqual(pool.feed_interval(rows, previous=None, new_items=2), 3 * 3600)
        self.assertEqual(pool.feed_interval(rows, previous=3 * 3600, new_items=0), 4.5 * 3600)
        self.assertEqual(pool.feed_interval([], previous=None, new_items=0), pool.MAX_INTERVAL_SECONDS)


ND_PAGE = '''<ul><li><h4 class="titles"><a href="/news/articleView.html?idxno=7">가온테크, 반도체 장비 수주</a></h4>
<p class="lead">가온테크가 장비를 수주했다.</p><em>2026.11.09 15:40</em></li></ul>'''


class CompanyPoolTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = pool.PublisherPoolStore(Path(temp.name) / 'pool.sqlite3')
        self.store.upsert_items(FEED_KEY, [{'title': '가온테크, 제조 AI 플랫폼 출시', 'url': 'https://www.etnews.com/1',
                                            'published_at': '2026-11-10T09:00:00+09:00', 'snippet': '가온테크 요약'}],
                                now=NOW.timestamp())
        self.robots = pool.RobotsCache(fetch=lambda url, timeout: (404, ''))
        self.requests = []
        CRAWL_HEALTH.reset()
        self.addCleanup(CRAWL_HEALTH.reset)
        env = patch.dict(os.environ, {'WEB_SEARCH_PUBLISHER_POOL': '1'})
        env.start()
        self.addCleanup(env.stop)

    def handler(self, request):
        self.requests.append(str(request.url))
        if 'hansbiz' in request.url.host:
            return httpx.Response(200, content=ND_PAGE.encode())
        return httpx.Response(200, content=b'<html></html>')

    def records(self):
        client = httpx.Client(transport=httpx.MockTransport(self.handler))
        return pool.company_pool_records(['가온테크'], '가온테크', now=NOW, deadline=time.monotonic() + 3,
                                         store=self.store, robots=self.robots, client=client)

    def test_site_search_and_feed_items_form_one_record_list(self):
        records = self.records()
        self.assertEqual({r['raw_payload_json']['method'] for r in records}, {'site_search', 'rss'})
        self.assertTrue(all(r['source'] == 'publisher_pool' for r in records))
        by_method = {r['raw_payload_json']['method']: r for r in records}
        self.assertEqual(by_method['site_search']['raw_payload_json']['publisher'], '한스경제')
        self.assertEqual(by_method['rss']['raw_payload_json']['publisher'], FEED.name)
        self.assertEqual(by_method['rss']['raw_payload_json']['grade'], FEED.grade)
        fetched = len(self.requests)
        self.records()
        self.assertEqual(len(self.requests), fetched, 'site search should come from the 6 h cache')

    def test_grades_narrow_adapters_and_feeds(self):
        with patch.dict(os.environ, {'WEB_SEARCH_PUBLISHER_GRADES': 'C'}):
            records = self.records()
        self.assertTrue(all(r['raw_payload_json']['grade'] == 'C' for r in records))
        self.assertFalse(any('hansbiz' in url for url in self.requests))

    def test_off_by_default(self):
        with patch.dict(os.environ, {'WEB_SEARCH_PUBLISHER_POOL': ''}):
            self.assertEqual(self.records(), [])


class NewsRoutingTest(unittest.TestCase):
    topics = ['인공지능 문서 편집 제품 출시', '해외 법인 설립 투자 확대', '공공기관 대규모 공급 계약 체결']

    def run_news(self, naver_topics, pool_topics):
        calls = []

        class Client:
            def __init__(self, provider):
                self.provider = provider

            def search(self, query, *, limit, query_intent):
                calls.append(self.provider)
                topics = naver_topics if self.provider == 'naver_news' else NewsRoutingTest.topics
                return [EvidenceRecord.build(source=self.provider, source_type='search_engine_result', title='한컴 ' + topic,
                                             url=f'https://{self.provider}{idx}.example/article',
                                             published_at=datetime.now(timezone.utc).isoformat())
                        for idx, topic in enumerate(topics)]

        def fake_pool(terms, query, **kwargs):
            calls.append('publisher_pool')
            return [EvidenceRecord.build(source='publisher_pool', source_type='publisher_feed', title='한컴 ' + topic,
                                         url=f'https://pool{idx}.example/article', raw_payload_json={'publisher': f'언론{idx}'},
                                         published_at=datetime.now(timezone.utc).isoformat()).to_dict()
                    for idx, topic in enumerate(pool_topics)]

        env = {'WEB_SEARCH_NEWS_SEARCH_MODE': 'adaptive', 'WEB_SEARCH_NEWS_VALUE_LLM_DISABLED': '0', 'WEB_SEARCH_PUBLISHER_POOL': '1'}
        with patch.dict(os.environ, env), patch.object(news, 'enrich_news_thumbnails'), \
                patch.object(news, 'classify_value_intents_llm', side_effect=approved_batch), \
                patch.object(pool, 'company_pool_records', side_effect=fake_pool):
            result = news.complete_news({'company': {'회사명': '한컴'}, 'limit': 3}, search_client_factory=Client)
        return result, calls

    def test_pool_fills_a_sparse_naver_result_without_buying_serper(self):
        result, calls = self.run_news(self.topics[:1], self.topics[1:])
        self.assertEqual(result['count'], 3)
        self.assertNotIn('serper', calls)
        self.assertEqual(result['subtasks'][0]['provider_calls'], {'naver_news': 1, 'publisher_pool': 1, 'serper': 0})
        self.assertIn({'provider': 'publisher_pool', 'query': '한컴'}, result['search_metadata']['queries'])
        hosts = {item['article_url'].split('/')[2] for item in result['items']}
        self.assertTrue(any(host.startswith('pool') for host in hosts))



    def test_serper_is_still_bought_when_both_free_sources_are_sparse(self):
        result, calls = self.run_news([], [])
        self.assertIn('serper', calls)
        self.assertEqual(result['count'], 3)


if __name__ == '__main__':
    unittest.main()
