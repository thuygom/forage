import unittest
from unittest.mock import patch

from core import crawlers
from core.crawl_health import CrawlHealth, CrawlRestingError, CRAWL_HEALTH
from core.resource_control import ResourceControl
from core.schema import CrawlResult


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class CrawlHealthTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.health = CrawlHealth(clock=self.clock)

    def test_two_blocks_rest_the_host_with_growing_backoff(self):
        url = 'https://news.example/a'
        self.health.record(url, status_code=403)
        self.health.check(url)
        self.health.record(url, blocked=True)
        with self.assertRaises(CrawlRestingError) as raised:
            self.health.check('https://www.news.example/b')
        self.assertEqual(int(raised.exception.seconds), 600)
        self.clock.now += 601
        self.health.check(url)
        self.health.record(url, status_code=429)
        self.health.record(url, status_code=429, retry_after=30)
        with self.assertRaises(CrawlRestingError) as raised:
            self.health.check(url)
        self.assertEqual(int(raised.exception.seconds), 1200)

    def test_failures_rest_briefly_after_five_and_success_resets(self):
        url = 'https://slow.example/x'
        for _ in range(4):
            self.health.record(url, failed=True)
        self.health.record(url)
        for _ in range(4):
            self.health.record(url, failed=True)
        self.health.check(url)
        self.health.record(url, failed=True)
        with self.assertRaises(CrawlRestingError) as raised:
            self.health.check(url)
        self.assertEqual(int(raised.exception.seconds), 120)

    def test_single_blocks_on_many_hosts_do_not_pause_everything(self):
        for host in ('a.example', 'b.example', 'c.example', 'd.example'):
            self.health.record(f'https://{host}/1', status_code=429)
        self.health.check('https://unrelated.example/')
        self.assertEqual(self.health.status()['global_rests_total'], 0)

    def test_channels_are_separate_and_many_rested_hosts_pause_direct_only(self):
        for host in ('a.example', 'b.example', 'c.example'):
            self.health.record(f'https://{host}/1', status_code=403)
            self.health.record(f'https://{host}/2', status_code=403)
        with self.assertRaises(CrawlRestingError) as raised:
            self.health.check('https://unrelated.example/')
        self.assertIn('many hosts', raised.exception.reason)
        self.health.check('https://unrelated.example/', 'firecrawl')
        self.health.check('https://a.example/1', 'firecrawl')
        status = self.health.status()
        self.assertEqual((status['direct_paused_seconds'], status['global_rests_total']), (900, 1))
        self.clock.now += 901
        self.health.check('https://unrelated.example/')

    def test_retry_after_longer_than_backoff_is_honoured(self):
        url = 'https://limited.example/'
        self.health.record(url, status_code=429)
        self.health.record(url, status_code=429, retry_after=3600)
        self.assertEqual(self.health.status()['resting_hosts'][0]['seconds_left'], 3600)


class FakeCrawler:
    name = 'static'

    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, 0

    def crawl(self, url):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


class ObservedCrawlerHealthTest(unittest.TestCase):
    def setUp(self):
        CRAWL_HEALTH.reset()
        self.addCleanup(CRAWL_HEALTH.reset)

    def test_blocked_results_rest_the_host_before_the_next_request(self):
        challenge = CrawlResult.build(url='https://blocked.example/a', crawler='static', status_code=403, text='Access denied')
        fake = FakeCrawler(challenge)
        observed = crawlers.ObservedCrawler(fake)
        with patch.object(crawlers, 'reusable_crawl', side_effect=lambda crawler, url, run: run()), \
                patch.object(crawlers, 'observe_crawl_result', return_value={'detected': False}):
            observed.crawl('https://blocked.example/a')
            observed.crawl('https://blocked.example/b')
            with self.assertRaises(CrawlRestingError):
                observed.crawl('https://blocked.example/c')
        self.assertEqual(fake.calls, 2)
        self.assertEqual(ResourceControl().status()['crawl_health']['resting_hosts'][0]['host'], 'blocked.example')

    def observe(self, fake, url):
        with patch.object(crawlers, 'reusable_crawl', side_effect=lambda crawler, url, run: run()), \
                patch.object(crawlers, 'observe_crawl_result', return_value={'detected': False}), \
                patch.object(crawlers, 'observe_crawl_exception'):
            return crawlers.ObservedCrawler(fake).crawl(url)

    def test_http_status_inside_static_errors_is_read(self):
        error = "Client error '403 Forbidden' for url 'https://shy.example/a'"
        fake = FakeCrawler(CrawlResult.build(url='https://shy.example/a', crawler='static', error=error))
        self.observe(fake, 'https://shy.example/a')
        self.observe(fake, 'https://shy.example/b')
        with self.assertRaises(CrawlRestingError):
            self.observe(fake, 'https://shy.example/c')

    def test_page_errors_are_not_host_failures(self):
        missing = CrawlResult.build(url='https://gone.example/a', crawler='static', error="Client error '404 Not Found' for url")
        for _ in range(8):
            self.observe(FakeCrawler(missing), 'https://gone.example/a')
            self.observe(FakeCrawler(CrawlResult.build(url='https://gone.example/a', crawler='auto', error='crawl deadline exhausted')),
                         'https://gone.example/a')
        self.assertEqual(CRAWL_HEALTH.status()['resting_hosts'], [])

    def test_network_failures_count_from_results_and_exceptions(self):
        timeout = CrawlResult.build(url='https://down.example/a', crawler='static', error='ReadTimeout: timed out')
        for _ in range(3):
            self.observe(FakeCrawler(timeout), 'https://down.example/a')
        for _ in range(2):
            with self.assertRaises(ConnectionRefusedError):
                self.observe(FakeCrawler(error=ConnectionRefusedError('Connection refused')), 'https://down.example/b')
        with self.assertRaises(CrawlRestingError):
            self.observe(FakeCrawler(timeout), 'https://down.example/c')

    def test_local_refusals_do_not_count_against_the_host(self):
        fake = FakeCrawler(error=crawlers.RobotsDeniedError('robots'))
        observed = crawlers.ObservedCrawler(fake)
        with patch.object(crawlers, 'reusable_crawl', side_effect=lambda crawler, url, run: run()), \
                patch.object(crawlers, 'observe_crawl_exception'):
            for _ in range(4):
                with self.assertRaises(crawlers.RobotsDeniedError):
                    observed.crawl('https://polite.example/')
        self.assertEqual(CRAWL_HEALTH.status()['resting_hosts'], [])


if __name__ == '__main__':
    unittest.main()
