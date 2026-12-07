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
    """Ouvre le dashboard ennexOS d'une centrale, intercepte les flux JSON et complète l'historique annuel."""
    url = f"https://ennexos.sunnyportal.com/{plant_id}/dashboard"
    now_paris = datetime.now(PARIS_TZ)
    aujourdhui_str = now_paris.strftime("%Y-%m-%d")

    donnees = {
        "puissance_direct_kw": 0.0,
        "equipements": [],
        "prod_journaliere_kwh": {},
        "courbe_jour": [],
    }
    req_historique_info = {}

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

                    if not req_historique_info:
                        try:
                            req_historique_info["url"] = r_url
                            req_historique_info["headers"] = dict(response.request.headers)
                            req_historique_info["body"] = response.request.post_data_json
                        except Exception:
                            pass

                # 2. Courbe de puissance du jour (W -> kW, heure locale Paris)
                elif chan == "Measurement.GridMs.TotW.Pv" and len(vals) > 20:
                    points_par_ts = {}
                    for v in vals:
                        if v.get("value") is None:
                            continue
                        dt_utc = datetime.fromisoformat(v["time"].replace("Z", "+00:00"))
                        dt_loc = dt_utc.astimezone(PARIS_TZ)
                        if dt_loc.strftime("%Y-%m-%d") == aujourdhui_str:
                            ts_str = dt_loc.strftime("%Y-%m-%d %H:%M:%S")
                            points_par_ts[ts_str] = {
                                "timestamp": ts_str,
                                "heure": dt_loc.strftime("%H:%M"),
                                "puissance_kw": round(v["value"] / 1000, 2),
                            }
                    points_tries = [points_par_ts[k] for k in sorted(points_par_ts)]
                    if len(points_tries) > len(donnees["courbe_jour"]):
                        donnees["courbe_jour"] = points_tries

    page.on("response", handle_response)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)

    if premier_login:
        try:
            btn_cookies = page.get_by_role(
                "button",
                name=re.compile(r"tout accepter|accepter|accept all|agree", re.I),
            ).first
            btn_cookies.wait_for(state="visible", timeout=8000)
            btn_cookies.click()
        except Exception:
            pass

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

        page.wait_for_selector("input[name='username'], #username", timeout=30000)
        page.fill("input[name='username'], #username", email)
        page.fill("input[name='password'], #password", password)
        page.click("input[type='submit'], button[type='submit'], #kc-login")

    page.wait_for_url(f"**/{plant_id}/dashboard**", timeout=45000)
    page.wait_for_timeout(15000)
    page.remove_listener("response", handle_response)

    # Rattrapage automatique des mois précédents de l'année en cours (ex: janv. -> nov.)
    if req_historique_info.get("body") and now_paris.month > 1:
        try:
            body_str = json.dumps(req_historique_info["body"])
            ts_list = sorted(set(re.findall(r"20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", body_str)))
            safe_headers = {
                k: v for k, v in req_historique_info["headers"].items()
                if k.lower() in ("authorization", "content-type", "accept")
            }
            if len(ts_list) >= 2 and ts_list[0] != ts_list[-1]:
                for m in range(1, now_paris.month):
                    d_from = f"{now_paris.year}-{m:02d}-01T00:00:00.000Z"
                    d_to = f"{now_paris.year}-{m + 1:02d}-01T00:00:00.000Z"
                    b_mois = body_str.replace(ts_list[0], d_from).replace(ts_list[-1], d_to)
                    resp_hist = page.context.request.post(
                        req_historique_info["url"],
                        data=b_mois,
                        headers=safe_headers,
                    )
                    if resp_hist.ok:
                        hist_data = resp_hist.json()
                        for serie in (hist_data if isinstance(hist_data, list) else []):
                            vals = serie.get("values") or []
                            if serie.get("channelId") == "Measurement.Metering.TotWhOut.Pv" and _est_serie_journaliere(vals):
                                for v in vals:
                                    if v.get("value") is not None:
                                        jour = v["time"][:10]
                                        donnees["prod_journaliere_kwh"][jour] = round(v["value"] / 1000, 2)
        except Exception as e:
            print(f"[SMA] Rattrapage historique partiel : {e}")

    return donnees


def _enregistrer_sqlite(site_key: str, kwc: float, prod_journaliere: dict):
    """Insère ou met à jour les productions journalières SMA dans production_ombrieres.db."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        colonnes = {
            row[1] for row in cur.execute("PRAGMA table_info(production_journaliere)").fetchall()
        }
        a_ratio = "ratio_kwh_kwc" in colonnes

        for jour, kwh in prod_journaliere.items():
            cur.execute(
                "DELETE FROM production_journaliere WHERE site_key = ? AND date = ?",
                (site_key, jour),
            )
            if a_ratio:
                ratio = round(kwh / kwc, 4) if kwc else 0.0
                cur.execute(
                    """
                    INSERT INTO production_journaliere (site_key, date, kwh_produits, ratio_kwh_kwc, source)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (site_key, jour, kwh, ratio, "sma_ennexos"),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO production_journaliere (site_key, date, kwh_produits, source)
                    VALUES (?, ?, ?, ?)
                    """,
                    (site_key, jour, kwh, "sma_ennexos"),
                )
        conn.commit()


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

                if res["prod_journaliere_kwh"]:
                    _enregistrer_sqlite(site_key, cfg["kwc"], res["prod_journaliere_kwh"])
                    print(
                        f"[SMA] {len(res['prod_journaliere_kwh'])} jours enregistrés en base pour {cfg['nom']}."
                    )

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


if __name__ == "__main__":
    collecter_sma()
