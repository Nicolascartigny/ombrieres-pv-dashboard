"""Configuration commune : référentiel des sites Mauges Énergies et objectifs."""
import os
import re
import unicodedata
from pathlib import Path

DB_PATH = Path(os.getenv("DB_PATH") or Path(__file__).parent / "production_ombrieres.db")
SMA_LIVE_PATH = DB_PATH.parent / "sma_live.json"

PUISSANCE_ANNONCEE_KWC = 987  # affichage de secours ; le dashboard somme SITES_REF

# aliases : mots (sans accents, minuscules) permettant de reconnaître chaque centrale
# dans la liste renvoyée par l'API Northbound FusionSolar.
SITES_REF = {
    "JUMELLIERE": {
        "nom": "La Jumellière (CEA)",
        "kwc": 270.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 290.0,
        "tarif_eur_mwh": 95.0,
        "aliases": ["jumelliere", "cea"],
    },
    "MINIERES": {
        "nom": "Les Minières (MSE)",
        "kwc": 190.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 207.0,
        "tarif_eur_mwh": 95.0,
        "aliases": ["minieres", "mse"],
    },
    "POLE_SANTE": {
        "nom": "Pôle Santé (ODA)",
        "kwc": 175.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 198.0,
        "tarif_eur_mwh": 95.0,
        "aliases": ["pole sante", "oda"],
    },
    "MAUGES_COM": {
        "nom": "Mauges Communauté (MC)",
        "kwc": 127.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 121.0,
        "tarif_eur_mwh": 95.0,
        "aliases": ["mauges communaute", "mc"],
    },
    "LA_LOGE": {
        "nom": "La Loge (BEM)",
        "kwc": 127.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 133.0,
        "tarif_eur_mwh": 95.0,
        "aliases": ["la loge", "bem"],
    },
    "COMPLEXE_SPORTIF": {
        "nom": "Complexe Sportif (SEV)",
        "kwc": 97.0,
        "categorie": "Ombrière",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 105.0,
        "tarif_eur_mwh": 91.2,
        "aliases": ["complexe sportif", "sev"],
    },
    "Déchèterie St Germain": {
        "nom": "Déchèterie St Germain (SEV)",
        "kwc": 22.0,
        "categorie": "Toiture",
        "fabricant": "fusionsolar",
        "api_active": True,
        "objectif_mwh": 22.5,
        "tarif_eur_mwh": 95.0,
        "aliases": ["st germain", "saint germain", "decheterie"],
    },
    "SMA_CTT_ST_ANDRE": {
        "nom": "CTT Est St-André (SEV)",
        "kwc": 90.2,
        "categorie": "Toiture",
        "fabricant": "sma",
        "plant_id": "10777165",
        "api_active": True,
        "objectif_mwh": 95.0,
        "tarif_eur_mwh": 124.3,  # 0,1243 €/kWh
    },
    "DECHETERIE_JALLAIS": {
        "nom": "Déchèterie de Jallais (BEM)",
        "kwc": 36.0,               # À vérifier/ajuster selon ta fiche PVsyst
        "categorie": "Toiture",
        "fabricant": "solaredge",
        "site_id": "",             # Lu depuis le secret SOLAREDGE_SITE_ID ou renseigné ici
        "api_active": False,       # Passer à True dès réception de la clé API SolarEdge
        "objectif_mwh": 39.0,      # À vérifier/ajuster selon ton productible PVsyst
        "tarif_eur_mwh": 124.3,
    },
    "TOITURE_POLE_SANTE_SEV": {
        "nom": "Toiture Pôle Santé (SEV)",
        "kwc": 126.0,              # À vérifier/ajuster selon ta fiche PVsyst
        "categorie": "Toiture",
        "fabricant": "isolarcloud",
        "api_active": False,       # Passer à True dès réception des clés iSolarCloud
        "objectif_mwh": 135.0,     # À vérifier/ajuster selon ton productible PVsyst
        "tarif_eur_mwh": 124.3,
    },
}

TOTAL_KWC = round(sum(float(s["kwc"]) for s in SITES_REF.values()), 2)
OBJECTIF_ANNUEL_KWH = sum(float(s["objectif_mwh"]) for s in SITES_REF.values()) * 1000


def _norm(texte: str) -> str:
    texte = unicodedata.normalize("NFKD", texte or "").encode("ascii", "ignore").decode("ascii")
    return texte.lower().strip()


def match_site(station_name: str):
    """Retourne la clé du site correspondant à un nom de centrale FusionSolar, ou None."""
    n = _norm(station_name)
    for key, site in SITES_REF.items():
        if site.get("fabricant") != "fusionsolar":
            continue
        for alias in site.get("aliases", []):
            if re.search(rf"\b{re.escape(alias)}\b", n):
                return key
    return None
