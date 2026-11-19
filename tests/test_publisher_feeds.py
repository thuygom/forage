import unittest
from urllib.parse import urlsplit

from core.publisher_feeds import EXCLUDED_FEEDS, GRADES, SOURCES, extract_feed, registrable_domain, source_domains


def rss(*items, ns=''):
    return ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0"%s><channel>%s</channel></rss>'
            % (ns, ''.join(items))).encode('utf-8')


def item(title, link, date_tag='', description=''):
    return f'<item><title>{title}</title><link>{link}</link>{date_tag}<description>{description}</description></item>'


class PublisherFeedPilotTests(unittest.TestCase):
    def test_rss_is_metadata_only_deduplicated_and_publisher_scoped(self):
        xml=b'''<rss><channel>
        <item><title>A &amp; B</title><link>https://www.m-i.kr/news/articleView.html?idxno=10</link><pubDate>Mon, 09 Nov 2026 15:40:32 +0900</pubDate><description>&lt;b&gt;new&lt;/b&gt; deal</description></item>
        <item><title>duplicate</title><link>https://www.m-i.kr/news/articleView.html?idxno=10</link></item>
        <item><title>not a publisher</title><link>https://www.m-i.kr.attacker.test/story</link></item>
        </channel></rss>'''
        got=extract_feed('maeil',xml)
        self.assertEqual(len(got),1);self.assertEqual(got[0]['title'],'A & B')
        self.assertEqual(got[0]['snippet'],'new deal');self.assertEqual(got[0]['published_at'],'2026-11-09T15:40:32+09:00')
        self.assertEqual(got[0]['source'],'매일일보')
    def test_unknown_source_and_dangerous_xml_fail_closed(self):
        for source,xml in [('unknown',b'<rss/>'),('maeil',b'<!DOCTYPE rss [<!ENTITY x "boom">]><rss/>'),('maeil','<!DOCTYPE rss [<!ENTITY x "boom">]><rss/>'.encode('utf-16'))]:
            with self.subTest(source=source),self.assertRaises(ValueError):extract_feed(source,xml)

    def test_zone_less_dates_become_kst_only_for_verified_feeds(self):
        naive = '<pubDate>2026-11-09 19:20:02</pubDate>'
        got = extract_feed('digitaltoday', rss(item('신제품 출시', 'https://www.digitaltoday.co.kr/news/articleView.html?idxno=1', naive)))
        self.assertEqual(got[0]['published_at'], '2026-11-09T19:20:02+09:00')
        # A feed not verified for zone-less times drops the item instead of guessing.
        self.assertEqual(extract_feed('etnews', rss(item('제목', 'https://www.etnews.com/1', naive))), [])


    def test_missing_or_garbage_dates_and_long_descriptions(self):
        body = '본문 ' * 2000
        got = extract_feed('ajunews_industry', rss(
            item('날짜 없음', 'https://www.ajunews.com/view/1'),
            item('이상한 날짜', 'https://www.ajunews.com/view/2', '<pubDate>어제 오후</pubDate>'),
            item('전문 피드', 'https://www.ajunews.com/view/3', '<pubDate>Mon, 09 Nov 2026 18:28:00 +0900</pubDate>', body)))
        self.assertEqual([x['url'] for x in got], ['https://www.ajunews.com/view/3'])
        self.assertEqual(len(got[0]['snippet']), 600)

    def test_escaped_text_inside_cdata_is_unescaped(self):
        date = '<pubDate>Mon, 09 Nov 2026 18:28:00 +0900</pubDate>'
        xml = rss(item('<![CDATA[업계 &amp;quot;반쪽 입법&amp;quot; &amp;amp; 우려]]>', 'https://www.ajunews.com/view/9', date,
                       '<![CDATA[삼성 &amp;quot;확대&amp;quot;]]>'),
                  item('R&amp;D 투자', 'https://www.ajunews.com/view/10', date))
        got = extract_feed('ajunews_industry', xml)
        self.assertEqual([x['title'] for x in got], ['업계 "반쪽 입법" & 우려', 'R&D 투자'])
        self.assertEqual(got[0]['snippet'], '삼성 "확대"')

    def test_feed_cannot_vouch_for_another_publishers_host(self):
        xml = rss(item('타사 기사', 'https://www.etnews.com/1', '<pubDate>Mon, 09 Nov 2026 18:28:00 +0900</pubDate>'))
        self.assertEqual(extract_feed('newsis_industry', xml), [])


class SourceRegistryTests(unittest.TestCase):
    def test_catalog_entries_are_graded_and_domain_scoped(self):
        self.assertGreater(len(SOURCES), 100)
        for key, source in SOURCES.items():
            with self.subTest(key=key):
                self.assertIn(urlsplit(source.url).scheme, ('http', 'https'))
                self.assertIn(source.grade, GRADES)
                self.assertEqual(source.domain, registrable_domain(source.domain))
                if source.grade in ('B', 'C'):
                    self.assertTrue(source.terms_evidence)


    def test_excluded_feeds_are_not_registered(self):
        self.assertFalse(set(EXCLUDED_FEEDS) & set(SOURCES))

    def test_registrable_domain_keeps_korean_second_level(self):
        self.assertEqual(registrable_domain('cdn.m-i.kr'), 'm-i.kr')
        self.assertEqual(registrable_domain('biz.heraldcorp.com'), 'heraldcorp.com')
        self.assertEqual(registrable_domain('news.mt.co.kr'), 'mt.co.kr')


class FeedFormatTests(unittest.TestCase):
    def test_atom_feeds_and_subdomain_links(self):
        xml = ('<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
               '<entry><title>R&amp;D 투자</title><link href="https://news.etnews.com/1"/>'
               '<published>2026-11-09T09:00:00+09:00</published><summary>요약</summary></entry>'
               '<entry><title>spoof</title><link href="https://etnews.com.attacker.test/2"/>'
               '<published>2026-11-09T09:00:00+09:00</published></entry></feed>').encode('utf-8')
        got = extract_feed('etnews', xml)
        self.assertEqual([(x['title'], x['url']) for x in got], [('R&D 투자', 'https://news.etnews.com/1')])

    def test_euc_kr_feeds_are_decoded(self):
        body = '<?xml version="1.0" encoding="euc-kr"?><rss><channel><item><title>한글 제목</title><link>https://www.etnews.com/3</link><pubDate>Mon, 09 Nov 2026 18:28:00 +0900</pubDate></item></channel></rss>'
        self.assertEqual(extract_feed('etnews', body.encode('cp949'))[0]['title'], '한글 제목')
        with self.assertRaises(ValueError):
            extract_feed('etnews', b'<?xml version="1.0" encoding="shift_jis"?><rss/>')


if __name__ == '__main__':
    unittest.main()
