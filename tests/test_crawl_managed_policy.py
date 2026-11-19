import unittest
from unittest.mock import Mock, patch

from scripts import serve_crawl_dashboard as dashboard


class CrawlManagedPolicyTest(unittest.TestCase):
    def test_auto_local_forces_managed_crawlers_off_through_http_handler(self):
        handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
        handler.send_crawl_response = Mock()
        handler.handle_crawl({'url': 'https://example.org/', 'crawler': 'auto_local', 'allow_managed': True})
        args, _ = handler.send_crawl_response.call_args
        self.assertEqual(args[0], 'auto')
        self.assertFalse(args[1]['allow_managed'])
        options = handler.crawl_request_options(args[1])
        self.assertFalse(options['allow_managed'])
        with patch.object(dashboard, 'create_crawler') as create:
            handler.run_crawler_result('auto', options)
        self.assertFalse(create.call_args.kwargs['allow_managed'])

    def test_crawl_usage_keeps_calling_workflow_and_purpose(self):
        context = dashboard.usage_context_from_request(
            {'X-LLM-Workflow': 'report', 'X-LLM-Purpose': 'official_company_research'},
            {'url': 'https://example.org/'}, '/api/crawl', 'web_search')
        self.assertEqual((context['workflow'], context['purpose']), ('report', 'official_company_research'))


if __name__ == '__main__':
    unittest.main()
