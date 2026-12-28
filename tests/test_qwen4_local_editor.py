from email.message import Message
import hashlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from chat_service import ChatError, Handler, LOOPBACK
from qwen4_chat import MODEL
from site_settings import qwen4_model_root


class LocalEditorTests(unittest.TestCase):
    def setUp(self):
        self.handler = object.__new__(Handler)
        self.handler.server = SimpleNamespace(app=SimpleNamespace(config={'port': 8088}))
        self.handler.client_address = (LOOPBACK, 10000)
        self.handler.path = '/local-editor/v1/models'
        self.handler.command = 'GET'
        self.handler.headers = Message()
        self.handler.headers['Host'] = f'{LOOPBACK}:8088'
        self.key = 'a' * 64
        self.handler.headers['Authorization'] = 'Bearer ' + self.key
        self.handler.send = lambda status, body: (status, body)

    def run_editor(self, configured):
        with patch('chat_service.site_value', return_value=configured), \
                patch('chat_service.startup_gate.qwen4_bound', return_value=True):
            return self.handler._local_editor()

    def test_enabled_for_configured_loopback_secret(self):
        status, response = self.run_editor(hashlib.sha256(self.key.encode()).hexdigest())
        self.assertEqual(status, 200)
        self.assertEqual(response['data'][0]['id'], MODEL)

    def test_absent_or_wrong_secret_is_denied(self):
        for invalid in ('', 'x' * 64, 'f' * 64):
            with self.subTest(invalid=invalid), self.assertRaises(ChatError) as denied:
                self.run_editor(invalid)
            self.assertEqual(denied.exception.status, 403)

    def test_browser_origin_is_denied_even_with_valid_secret(self):
        self.handler.headers['Origin'] = 'http://localhost:8088'
        with self.assertRaises(ChatError) as denied:
            self.run_editor(hashlib.sha256(self.key.encode()).hexdigest())
        self.assertEqual(denied.exception.status, 403)

    def test_model_root_must_be_explicit_absolute_local_path(self):
        for invalid in ('', 'models/relative', r'\\fileserver\models'):
            with self.subTest(invalid=invalid), patch('site_settings.site_value', return_value=invalid):
                with self.assertRaises(ValueError):
                    qwen4_model_root()
        with tempfile.TemporaryDirectory() as root, patch('site_settings.site_value', return_value=root):
            self.assertEqual(str(qwen4_model_root()), root)


if __name__ == '__main__':
    unittest.main()
