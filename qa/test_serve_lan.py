from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from serve_lan_windows import use_lan_invitations

URL = 'https://192.168.1.25:8445'


class LanInvitationTests(unittest.TestCase):
    def check(self, current, expected):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'qa.env'
            config.write_text(f'SMTP_PORT=587\nINVITATION_BASE_URL={current}\n', encoding='utf-8')
            changed = use_lan_invitations(URL, {'INVITATION_BASE_URL': current}, config)
            self.assertEqual(config.read_text(encoding='utf-8'), f'SMTP_PORT=587\nINVITATION_BASE_URL={expected}\n')
            self.assertEqual(changed, current != expected)

    def test_local_addresses_follow_the_lan_url(self):
        for current in ('http://localhost:8084', 'http://127.0.0.1:8084', 'https://10.0.0.8:8445', URL):
            with self.subTest(current=current):
                self.check(current, URL)

    def test_public_or_missing_address_is_preserved(self):
        for current in ('https://geocattle.example.invalid', ''):
            with self.subTest(current=current):
                self.check(current, current)


if __name__ == '__main__':
    unittest.main()
