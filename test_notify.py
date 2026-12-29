import unittest
import colorsys
from unittest.mock import patch
import wled_notify as app


class NotificationTests(unittest.TestCase):
    def test_discord_badge(self):
        for text in ("0 notifications", "1 notification", "9 notifications"):
            self.assertTrue(app.read_badge(text, False))
        self.assertFalse(app.read_badge("Unread messages", False))
        self.assertFalse(app.read_badge("No Notifications", False))
        self.assertIsNone(app.read_badge("missing", False))

    def test_combined(self):
        base = [[240, 205, 130]] * 3
        tg = app.tint(base[0], "telegram")
        dc = app.tint(base[0], "discord")
        for flags, expected in [
            ((False, False), base),
            ((True, False), [tg] * 3),
            ((False, True), [dc] * 3),
            ((True, True), [tg, tg, dc]),
        ]:
            self.assertEqual(app.persistent_colors(base, flags), expected)

    def test_dark_frame(self):
        with patch.object(app, "PIXELS", range(6, 9)):
            for flags in [(True, False), (False, True), (True, True), (False, False)]:
                colors = app.persistent_colors([[0, 0, 0]] * 3, flags)
                frame = app.make_packet(16, colors)
                self.assertEqual(frame[:2], bytes([2, 3]))
                self.assertEqual(frame[2:20], bytes(18))
                self.assertEqual(frame[20:29], bytes(sum(colors, [])))
                self.assertEqual(frame[29:], bytes(21))
            with self.assertRaises(ValueError):
                app.make_packet(7, colors)

    def test_independent_brightness(self):
        with patch.dict(app.options, brightness=40, dark_brightness=20):
            for label in ("telegram", "discord"):
                self.assertEqual(max(app.tint([180, 30, 40], label)), 102)
                self.assertEqual(max(app.tint([0, 0, 0], label, dark=True)), 51)
            self.assertEqual(
                max(app.persistent_colors([[0, 0, 0]] * 3, (True, True), dark=True)[2]),
                51,
            )

    def test_menu_persistence(self):
        import json, tempfile
        from pathlib import Path
        from unittest.mock import Mock

        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(app.options),
            patch.object(app, "enqueue"),
        ):
            path = Path(d) / "settings.json"
            path.write_text('{"host":"wled.local","first_led":4}')
            with patch.object(app, "settings", path):
                group = app.tuning_menu().items[0]
                item = next(i for i in group.submenu.items if i.text == "40 %")
                item(Mock())
                self.assertTrue(item.checked)
                cfg = json.loads(path.read_text())
                self.assertEqual(
                    cfg, dict(host="wled.local", first_led=4, brightness=40)
                )
                self.assertEqual(app.read_options(cfg)["brightness"], 40)
                self.assertRaises(ValueError, app.save_options, {"brightness": 101})

    def test_sizes(self):
        for size in range(1, 21):
            base = [[220, 100, 10]] * size
            colors = app.persistent_colors(base, (True, True))
            self.assertEqual(len(colors), size)
            self.assertEqual(
                colors.count(app.tint(base[0], "telegram")), (size + 1) // 2
            )
            self.assertEqual(app.resize_colors(colors, base[:1]), colors[:1])
            self.assertEqual(app.resize_colors(colors[:1], base), colors[:1] + base[1:])
        for size in (0, 21, True):
            self.assertRaises(ValueError, app.read_options, {"led_count": size})

    def test_count_menu(self):
        from unittest.mock import Mock

        zones = [dict(start=3, stop=11, n="test")]
        with (
            patch.object(app, "PIXELS", range(5, 8)),
            patch.object(app, "SEGMENT", "test"),
            patch.object(app, "read_state", return_value={"state": {"seg": zones}}),
            patch.object(app, "save_options") as save,
        ):
            group = app.tuning_menu().items[2].submenu
            marker = Mock()
            group.items[5](marker)
            save.assert_called_once_with({"led_count": 6})
            group.items[6](marker)
            marker.notify.assert_called_once()
            self.assertEqual(save.call_count, 1)

    def test_title(self):
        self.assertEqual(app.unread("Telegram (12)"), 12)
        self.assertEqual(app.unread("Telegram (4) - chat"), 0)

    def test_hold(self):
        with patch.object(app, "enqueue") as send:
            for n in (0, 1, 2, 4, 1, 0):
                app.set_count(n)
                self.assertEqual(app.hold.is_set(), n >= 1)
            self.assertEqual(send.call_count, 2)

    def test_event(self):
        xml = '<Event><EventData><Data Name="AppUserModelId">{}</Data></EventData></Event>'
        self.assertEqual(
            app.identify(xml.format("com.squirrel.Discord.Discord")), "discord"
        )
        self.assertIsNone(app.identify(xml.format("Other")))

    def test_rotation(self):
        for rgb in ([200, 150, 100], [255, 0, 0], [0, 140, 200], [90, 40, 120]):
            hue = colorsys.rgb_to_hsv(*rgb)[0]
            for label, degrees in (("telegram", 180), ("discord", 255)):
                c = app.tint(rgb, label)
                self.assertEqual(max(c), 255)
                shift = (colorsys.rgb_to_hsv(*c)[0] - hue) % 1
                self.assertAlmostEqual(shift * 360, degrees, delta=1)

    def test_fade(self):
        start = [[255, 0, 0], [0, 255, 0], [50, 60, 70]]
        end = [app.tint(rgb, "telegram") for rgb in start]
        frames = [app.blend(start, end, i / 16) for i in range(17)]
        self.assertEqual(frames[0], start)
        self.assertEqual(frames[-1], end)
        for i in range(3):
            for channel in range(3):
                values = [frame[i][channel] for frame in frames]
                self.assertIn(values, [sorted(values), sorted(values, reverse=True)])

    def test_neutral(self):
        for v in (0, 64, 255):
            tg, dc = (app.tint([v] * 3, name) for name in ("telegram", "discord"))
            self.assertNotEqual(tg, dc)
            self.assertGreater(tg[1], tg[0])
            self.assertGreater(dc[0], dc[1])
            self.assertEqual(max(tg), 255)
            self.assertEqual(max(dc), 255)


if __name__ == "__main__":
    unittest.main()
