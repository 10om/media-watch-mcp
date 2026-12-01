import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from media_watch.amap import search
from media_watch.store import Store


class AmapTest(unittest.TestCase):
    def test_places_and_no_secret_disclosure(self):
        payload={'status':'1','pois':[{'id':'B001','name':'示例面馆','location':'116.1,39.1',
                    'address':'测试路','business':{'rating':'4.5','cost':'40','tel':'private'}}]}
        with TemporaryDirectory() as root, patch.dict(os.environ,{'AMAP_MAPS_API_KEY':'secret-key'}), \
             patch('media_watch.amap.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**k: io.BytesIO(json.dumps(payload).encode())
            store=Store(Path(root)/'db')
            result=search(store,'面馆','北京市',True)
            self.assertEqual(result['status'],'ok')
            self.assertEqual(result['items'][0]['business']['cost'],'40')
            self.assertNotIn('tel',str(result))
            self.assertNotIn('secret-key',str(result))
            self.assertEqual(search(store,'面馆')['local_requests_used'],2)

    def test_refusal_persists_and_stops_calls(self):
        with TemporaryDirectory() as root, patch.dict(os.environ,{'AMAP_MAPS_API_KEY':'secret-key'}), \
             patch('media_watch.amap.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**k: io.BytesIO(b'{"status":"0","infocode":"10003"}')
            db=Path(root)/'db'
            self.assertEqual(search(Store(db),'面馆')['status'],'paused')
            self.assertEqual(search(Store(db),'面馆')['status'],'paused')
            self.assertEqual(opener.return_value.open.call_count,1)

    def test_region_required_for_city_limit(self):
        with TemporaryDirectory() as root, patch.dict(os.environ,{'AMAP_MAPS_API_KEY':'secret-key'}):
            self.assertEqual(search(Store(Path(root)/'db'),'面馆',city_limit=True)['status'],'invalid_request')
