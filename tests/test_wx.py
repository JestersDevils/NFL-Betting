import unittest

from nflbet.model import wx


class Weather(unittest.TestCase):
    def test_indoor_is_neutral(self):
        g = {"game_id": "x", "roof": "dome", "result": 3}
        self.assertEqual(wx.raw(g), wx.INDOOR)
        v = wx.vector(g)
        self.assertEqual(v[0], 1.0)
        self.assertEqual(v[2], 0.0)       # no wind
        self.assertEqual(v[3], 0.0)       # no rain

    def test_live_forecast_used_before_the_game(self):
        g = {"game_id": "none", "roof": "outdoors", "result": None}
        live = {"temp_f": 30.0, "wind_mph": 20.0, "precip_in": 0.3}
        v = wx.vector(g, live)
        self.assertAlmostEqual(v[1], -1.5)     # (30 - 60) / 20
        self.assertAlmostEqual(v[2], 2.0)      # 20 mph / 10
        self.assertAlmostEqual(v[3], 1.2)      # 0.3 in / 0.25
        self.assertEqual(v[4], 1.0)            # snow: cold and wet

    def test_nflverse_reading_and_default(self):
        self.assertEqual(wx.raw({"game_id": "none", "roof": "outdoors", "result": 1, "temp": 45, "wind": 9})[1:3], (45, 9))
        self.assertEqual(wx.raw({"game_id": "none", "roof": "outdoors", "result": 1}), wx.DEFAULT)

    def test_moved_stadiums(self):
        self.assertEqual(wx.location("LV", 2015), wx.MOVED[("LV", 2019)])
        self.assertEqual(wx.location("LAC", 2016), wx.MOVED[("LAC", 2016)])
        self.assertEqual(wx.location("LAC", 2018), wx.MOVED[("LAC", 2019)])
        self.assertNotEqual(wx.location("LV", 2021), wx.MOVED[("LV", 2019)])

    def test_kickoff_is_eastern(self):
        t = wx.kickoff_utc({"gameday": "2025-12-07", "gametime": "13:00"})
        self.assertEqual((t.hour, t.minute), (18, 0))


if __name__ == "__main__":
    unittest.main()
