# Importer des ventes conclues

Prépare un fichier JSON à partir de tes propres transactions ou d’un export que tu es autorisé à utiliser. Chaque entrée représente une carte seule d’occasion vendue en état de marche. Utilise le prix payé pour la carte en euros, hors port et frais acheteur.

Exemple fictif de structure pour `ventes.json` :

```json
[
  {
    "source": "mon-export",
    "id": "transaction-001",
    "date": "2026-11-15",
    "gpu": "RTX 4070 SUPER",
    "vram_go": 12,
    "prix_paye_eur": 240
  }
]
```

Depuis le dossier du bot, lance `.venv/bin/python veille.py --importer-ventes ventes.json`. Garde la même source et le même identifiant lors d’une correction pour actualiser la vente. L’import est annulé si une ligne est invalide.

Le bot affiche la médiane des ventes importées des 90 derniers jours pour le modèle et la quantité de mémoire identifiés. Il utilise cette médiane dans ses seuils à partir de cinq ventes.
