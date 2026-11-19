import io
import json
import unittest
from unittest.mock import patch

from core.storage import dump_document,load_document,json_response_body,dump_value,load_value
from scripts.serve_crawl_dashboard import DashboardHandler


class ToonBoundaryTest(unittest.TestCase):
    def test_scalar_projection_strings_preserve_json_types(self):
        for value in ('NaN','Infinity','-Infinity','null','true','1.0',True,False,None,7):
            restored=load_value(dump_value(value))
            self.assertEqual(restored,value)
            self.assertIs(type(restored),type(value))

    def test_storage_decode_selection_and_real_json_writer_preserve_types(self):
        original={'items':[{'id':9007199254740993,'title':'한글, "인용"\n다음 줄','keep':True,'value':None},
                           {'id':2,'keep':False}], 'accountId':'test-account'}
        decoded=load_document(dump_document(original))
        selected={'items':[item for item in decoded['items'] if item['keep']]}
        handler=object.__new__(DashboardHandler)
        handler.wfile=io.BytesIO()
        headers={}
        with patch.object(handler,'send_response') as status,patch.object(handler,'send_header',side_effect=lambda k,v:headers.update({k:v})),patch.object(handler,'end_headers'):
            handler.send_json(selected)
        status.assert_called_once_with(200)
        self.assertEqual(headers['Content-Type'],'application/json; charset=utf-8')
        self.assertEqual(json.loads(handler.wfile.getvalue()),{'items':[original['items'][0]]})

    def test_private_raw_storage_and_string_root_fail_closed_with_json_error(self):
        for value in ('items[1]{id}:\n  PRIVATE',{'nested':{'payload_toon':'PRIVATE'}},
                      {'items':'PRIVATE'}, {'profile':'PRIVATE'}):
            handler=object.__new__(DashboardHandler)
            handler.wfile=io.BytesIO()
            handler._news_request_payload={'company':{'회사명':'테스트기업'}}
            headers={}
            with patch.object(handler,'send_response') as status,patch.object(handler,'send_header',side_effect=lambda k,v:headers.update({k:v})),patch.object(handler,'end_headers'),patch('scripts.serve_crawl_dashboard.log_news_execution') as exported:
                handler.send_json(value)
            status.assert_called_once_with(500)
            self.assertTrue(headers['Content-Type'].startswith('application/json'))
            self.assertIsInstance(json.loads(handler.wfile.getvalue()),dict)
            self.assertNotIn(b'PRIVATE',handler.wfile.getvalue())
            self.assertNotIn('PRIVATE',json.dumps(exported.call_args.args[1]))
            self.assertEqual(exported.call_args.args[2],500)

    def test_invalid_toon_does_not_fall_back_to_raw_or_legacy_payload(self):
        with self.assertRaisesRegex(ValueError,'could not be decoded'):
            load_document('items[2]{id}:\n  PRIVATE',{'items':[]})
        with self.assertRaises(ValueError):
            load_document('PRIVATE')
