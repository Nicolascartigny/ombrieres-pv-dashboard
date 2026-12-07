"""Collecteur automatique pour les centrales SMA sur ennexOS Sunny Portal."""

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

from config import DB_PATH, SITES_REF, SMA_LIVE_PATH

PARIS_TZ = ZoneInfo("Europe/Paris")


def _est_serie_journaliere(vals: list) -> bool:
    """Vérifie que l'écart entre deux points est d'environ 24h (exclut mensuel/annuel)."""
    if len(vals) < 2:
        return False
    try:
        t0 = datetime.fromisoformat(vals[0]["time"].replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(vals[1]["time"].replace("Z", "+00:00"))
        ecart_h = abs((t1 - t0).total_seconds()) / 3600
        return 22 <= ecart_h <= 26
    except Exception:
        return False


def _extraire_site_sma(page, email: str, password: str, plant_id: str, premier_login: bool) -> dict:
    """Charge le dashboard ennexOS d'une centrale et intercepte les flux JSON."""
    url = f"https://ennexos.sunnyportal.com/{plant_id}/dashboard"
    aujourdhui_str = datetime.now(PARIS_TZ).strftime("%Y-%m-%d")

    donnees = {
        "puissance_direct_kw": 0.0,
        "equipements": [],
        "prod_journaliere_kwh": {},
        "courbe_jour": [],
    }

    def handle_response(response):
        if response.status != 200 or "uiapi.sunnyportal.com" not in response.url:
            return
        try:
            data = response.json()
        except Exception:
            return

        r_url = response.url
        if "/widgets/gauge/power" in r_url:
            donnees["puissance_direct_kw"] = round((data.get("value") or 0) / 1000, 2)

        elif "/widgets/states" in r_url and isinstance(data, list):
            donnees["equipements"] = [
                {"nom": d.get("name"), "etat": d.get("state")} for d in data
            ]

        elif "/measurements/search" in r_url and isinstance(data, list):
            for serie in data:
                chan = serie.get("channelId")
                vals = serie.get("values") or []

                # 1. Production journalière (Wh -> kWh)
                if chan == "Measurement.Metering.TotWhOut.Pv" and _est_serie_journaliere(vals):
                    for v in vals:
                        if v.get("value") is not None:
                            jour = v["time"][:10]
                            donnees["prod_journaliere_kwh"][jour] = round(v["value"] / 1000, 2)

                # 2. Courbe intraday du jour (W -> kW, convertie en heure locale Paris)
                elif chan == "Measurement.GridMs.TotW.Pv" and len(vals) > 20:
                    points_jour = []
                    for v in vals:
                        if v.get("value") is None:
                            continue
                        dt_utc = datetime.fromisoformat(v["time"].replace("Z", "+00:00"))
                        dt_loc = dt_utc.astimezone(PARIS_TZ)
                        if dt_loc.strftime("%Y-%m-%d") == aujourdhui_str:
                            points_jour.append({
                                "timestamp": dt_loc.strftime("%Y-%m-%d %H:%M:%S"),
                                "heure": dt_loc.strftime("%H:%M"),
                                "puissance_kw": round(v["value"] / 1000, 2),
                            })
                    if len(points_jour) > len(donnees["courbe_jour"]):
                        donnees["courbe_jour"] = points_jour

    page.on("response", handle_response)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)

    if premier_login:
        # Accepter les cookies si affichés
        try:
            btn_cookies = page.get_by_role(
                "button",
                name=re.compile(r"tout accepter|accepter|accept all|agree", re.I),
            ).first
            btn_cookies.wait_for(state="visible", timeout=8000)
            btn_cookies.click()
        except Exception:
            pass

        # Cliquer sur « Je m'inscris » / « Se connecter »
        try:
            btn_login = page.locator("button, a, [role='button']").filter(
                has_text=re.compile(
                    r"(m['’]inscris|s['’]inscrire|s['’]identifier|se\s+connecter|connexion|log\s*in|sign\s*in|anmelden)",
                    re.I,
                )
            ).first
            btn_login.wait_for(state="visible", timeout=8000)
            btn_login.click()
        except Exception:
            pass

        # Remplissage Keycloak
        page.wait_for_selector("input[name='username'], #username", timeout=30000)
        page.fill("input[name='username'], #username", email)
        page.fill("input[name='password'], #password", password)
        page.click("input[type='submit'], button[type='submit'], #kc-login")

    page.wait_for_url(f"**/{plant_id}/dashboard**", timeout=45000)
    page.wait_for_timeout(15000)
    page.remove_listener("response", handle_response)
    return donnees


def collecter_sma():
    """Collecte tous les sites SMA déclarés dans SITES_REF."""
    sites_sma = {
        k: v for k, v in SITES_REF.items()
        if v.get("fabricant") == "sma" and v.get("plant_id")
    }
    if not sites_sma:
        return

    email = os.environ.get("SMA_EMAIL", "").strip()
    password = os.environ.get("SMA_PASSWORD", "").strip()
    if not email or not password:
        print("[SMA] Secrets SMA_EMAIL / SMA_PASSWORD absents : collecte SMA ignorée.")
        return

    live_global = {
        "updated_at": datetime.now(PARIS_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "sites": {},
    }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="fr-FR")
        page = context.new_page()

        for idx, (site_key, cfg) in enumerate(sites_sma.items()):
            plant_id = str(cfg["plant_id"])
            print(f"[SMA] Collecte de {cfg['nom']} (ID {plant_id})...")
            try:
                res = _extraire_site_sma(
                    page, email, password, plant_id, premier_login=(idx == 0)
                )

                # Mise à jour de la base SQLite (sans doublon)
                if res["prod_journaliere_kwh"]:
                    with closing(sqlite3.connect(DB_PATH)) as conn:
                        cur = conn.cursor()
                        for jour, kwh in res["prod_journaliere_kwh"].items():
                            cur.execute(
                                "DELETE FROM production_journaliere WHERE site_key = ? AND date = ?",
                                (site_key, jour),
                            )
                            cur.execute(
                                "INSERT INTO production_journaliere (site_key, date, kwh_produits, source) VALUES (?, ?, ?, ?)",
                                (site_key, jour, kwh, "sma_ennexos"),
                            )
                        conn.commit()
                    print(f"[SMA] {len(res['prod_journaliere_kwh'])} jours enregistrés en base pour {cfg['nom']}.")

                live_global["sites"][site_key] = {
                    "nom": cfg["nom"],
                    "puissance_direct_kw": res["puissance_direct_kw"],
                    "equipements": res["equipements"],
                    "courbe_jour": res["courbe_jour"],
                }
            except Exception as e:
                print(f"[SMA] Erreur sur {cfg['nom']} : {e}")

        browser.close()

    if live_global["sites"]:
        SMA_LIVE_PATH.write_text(
            json.dumps(live_global, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"[SMA] Fichier {SMA_LIVE_PATH.name} mis à jour.")
