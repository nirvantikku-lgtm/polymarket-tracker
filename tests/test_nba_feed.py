import sqlite3
import unittest
from nba_feed import reserve, match, compare, SCHEMA

T=1800000000
class Feed(unittest.TestCase):
    def setUp(self):
        self.game=dict(sport_key="basketball_nba",home_team="Toronto Raptors",
                       away_team="New Orleans Pelicans",commence_time=T+900,
                       bookmakers=[dict(key=k,last_update=T,markets=[dict(key="h2h",
                       outcomes=[dict(name="Toronto Raptors",price=1.8),
                                 dict(name="New Orleans Pelicans",price=2.1)])]) for k in "ABC"])

    def test_swapped(self):
        pair=match(["Pelicans","Raptors"],T+900,[self.game])
        self.assertAlmostEqual(compare(pair,T)["fair_prob_a"],1.8/3.9)

    def test_expired(self):
        pair=match(["Pelicans","Raptors"],T+900,[self.game])
        self.assertEqual(compare(pair,T+121)["status"],"STALE_ODDS")

    def test_ambiguous(self):
        self.assertIsNone(match(["Pelicans","Raptors"],T+900,[self.game]*2))

    def test_cap(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        self.assertTrue(reserve(db,T))
        self.assertFalse(reserve(db,T+7199))
        self.assertTrue(reserve(db,T+7200))
        db.executemany("INSERT INTO calls(at) VALUES(?)",[(T-i-1,) for i in range(370)])
        db.commit()
        self.assertFalse(reserve(db,T+14400))
