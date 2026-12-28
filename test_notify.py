import unittest
from unittest.mock import patch
import wled_notify as app


class NotificationTests(unittest.TestCase):
    def test_title(self):
        self.assertEqual(app.unread("Telegram (12)"), 12)
        self.assertEqual(app.unread("Telegram (4) - chat"), 0)

    def test_hold(self):
        with patch.object(app, "enqueue") as send:
            for n in (0, 1, 2, 4, 1, 0):
                app.set_count(n)
                self.assertEqual(app.hold.is_set(), n >= 2)
            self.assertEqual(send.call_count, 2)

    def test_event(self):
        xml = '<Event><EventData><Data Name="AppUserModelId">{}</Data></EventData></Event>'
        self.assertEqual(
            app.identify(xml.format("com.squirrel.Discord.Discord")), "discord"
        )
        self.assertIsNone(app.identify(xml.format("Other")))

    def test_colors(self):
        for label, channel in [("telegram", 1), ("discord", 0)]:
            c = app.tint([200, 150, 100], label)
            self.assertGreater(c[2], c[channel])
            self.assertGreater(c[channel], c[1 - channel])


if __name__ == "__main__":
    unittest.main()
