import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import dashboard
import veille


class OccasionsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "veille.sqlite3"
        self.ad = veille.Ad("RTX 3090 · occasion", Decimal("250.50"),
                            veille.SITE + "/ad/accessoires_informatique/123", "fonctionne parfaitement",
                            buyer_fee=Decimal("3.45"))
        self.thresholds = {("GPU", "rtx 3090"): Decimal(330)}

    def process(self, ad):
        with patch.object(veille, "notify") as notify:
            veille.handle_results(self.state, {"123": ad}, self.thresholds, "")
            return notify.call_count

    def rows(self):
        return dashboard.snapshot(self.state, "", 1)[0]

    def test_price_changes_and_rejections(self):
        self.assertEqual(self.process(self.ad), 1)
        self.assertEqual(self.process(self.ad), 0)
        self.assertEqual(len(self.rows()), 1)
        html = dashboard.card(self.rows()[0])
        for expected in ["250,50 €", "253,95 €", "RTX 3090 · occasion"]:
            self.assertIn(expected, html)
        self.assertEqual(self.process(self.ad._replace(price=Decimal("240"))), 1)
        self.assertEqual(len(self.rows()), 1)
        for change in [dict(price=Decimal(320)), dict(details="non testée"),
                       dict(details="prix fictif"), dict(title="RTX 3090 HS"),
                       dict(details="carte déjà vendue"), dict(title="RTX 3090 ventilateur pour GPU")]:
            with self.subTest(change=change):
                self.process(self.ad)
                self.assertEqual(self.process(self.ad._replace(**change)), 0)
                self.assertFalse(self.rows())

    def test_missing_pcb_and_buyer_requests(self):
        description = ("Bonjour, je recherche une 9070xt sapphire pulse ou xfx mercury pour upgrade ma configuration "
                       "actuelle, n'hésitez pas à me contacter si vous en avez une à vendre avec un tarif raisonnable, "
                       "les cartes graphiques ayant servies au mining ou à réparer ne m'intéresse pas")
        for model, detail, reason in [
                ("RTX 4090 founder édition sans pcb", "", "carte sans PCB"),
                ("RTX 4090", "PCB non fourni", "carte sans PCB"),
                ("RX 9070 XT", description, "demande d’achat"),
                ("RX 9070 XT", "Bonjour, je recherche une 9070xt Sapphire Pulse", "demande d’achat")]:
            with self.subTest(model=model, detail=detail):
                ad = self.ad._replace(title=model, details=detail)
                self.assertEqual(veille.classify(ad), (None, reason))
                self.process(self.ad)
                self.assertEqual(self.process(ad), 0)
                self.assertFalse(self.rows())
        self.assertIsNotNone(veille.classify(self.ad._replace(details="PCB intact, je cherche la facture."))[0])

    def test_freshness_and_legacy_history(self):
        self.process(self.ad)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute("UPDATE current_deals SET seen=?", (int(time.time())-90000,))
            self.assertTrue(db.execute("SELECT id FROM deals").fetchone())
        self.assertFalse(self.rows())

    def test_sold_status_with_separate_badge_and_structured_results(self):
        title = "PC Gaming - Ryzen 7 7800X3D - RTX 5070 Ti - 32 Gb DDR5 - 2 To SSD NVMe"
        item = {"url": self.ad.link, "subject": title, "price": [250]}
        other = dict(item, url=self.ad.link.replace("123", "124"))
        def parse(badge, record):
            html = f'<article><span>{badge}</span><a href="{self.ad.link}">{title}</a></article>'
            data = {"props":{"pageProps":{"searchData":{"ads":[record, other]}}}}
            return veille.read_ads(html + f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>')
        self.thresholds["PC", "rtx 5070 ti"] = Decimal(500)
        self.assertEqual(self.process(parse("", item)["123"]), 1)
        ads = parse("Article vendu", item)
        self.assertEqual(veille.classify(ads["123"]), (None, "article vendu"))
        self.assertFalse(ads["124"].sold)
        self.assertEqual(self.process(ads["123"]), 0)
        self.assertFalse(self.rows())
        self.assertTrue(parse("", dict(item, price=[], status="sold"))["123"].sold)
        self.assertEqual(veille.classify(self.ad._replace(details="**Article vendu**"))[1], "article vendu")
        self.assertIsNotNone(veille.classify(self.ad._replace(details="Article vendu avec sa boîte."))[0])

    def test_pc_gpu_reference_cannot_raise_comparable_limit(self):
        self.process(self.ad)
        with closing(sqlite3.connect(self.state)) as db, db:
            for kind, cents in [("GPU", 50000), ("PC", 40000)]:
                db.executemany("INSERT INTO offers VALUES(?,?,?,?,?,NULL)",
                               [(kind+str(i),kind,"rtx 3090 24go",cents,int(time.time())) for i in range(8)])
        self.thresholds["PC", "rtx 3090"] = Decimal(520)
        pc = self.ad._replace(title="PC gamer RTX 3090", price=Decimal(350))
        self.assertEqual(self.process(pc), 0)
        self.assertFalse(self.rows())
        self.process(pc._replace(price=Decimal(290)))
        self.assertEqual(self.rows()[0][0], "PC")

    def test_prices_and_search_boundaries(self):
        for raw, expected in [("1 249,90", "1249.90"), ("249.90", "249.90"), ("1.249", "1249")]:
            card = f'<a href="{self.ad.link}"><h2>RTX 3090</h2><span>{raw} €</span></a>'
            self.assertEqual(veille.read_ads(card)["123"].price, Decimal(expected))
        data = {"props":{"pageProps":{"searchData":{"ads":[]}}}}
        self.assertFalse(veille.read_ads(card + f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>'))


if __name__ == "__main__":
    unittest.main()
