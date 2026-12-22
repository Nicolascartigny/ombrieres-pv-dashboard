"""Tableau de bord Streamlit : suivi des installations photovoltaïques Mauges Énergies."""
import calendar
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import requests
import streamlit as st

from config import DB_PATH, OBJECTIF_ANNUEL_KWH, PUISSANCE_ANNONCEE_KWC, SITES_REF, SMA_LIVE_PATH, TOTAL_KWC, match_site

TZ = ZoneInfo("Europe/Paris")
MOIS = ["Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin", "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
REPARTITION_MENSUELLE = [0.02, 0.05, 0.09, 0.11, 0.13, 0.14, 0.15, 0.13, 0.10, 0.05, 0.02, 0.01]
RELEVES_MANUELS_PATH = DB_PATH.parent / "releves_manuels.csv"
SE_LIVE_PATH = DB_PATH.parent / "solaredge_live.json"
LOGO_PATH = Path(__file__).resolve().parent / "logo_mauges.png"

# Coordonnées centrales du territoire des Mauges (Beaupréau-en-Mauges / Sèvremoine)
MAUGES_LAT = 47.21
MAUGES_LON = -0.99

PALETTE = px.colors.qualitative.Set2 + px.colors.qualitative.Set3
COULEURS = dict(zip([s["nom"] for s in SITES_REF.values()], PALETTE))
SITE_CFG_PAR_NOM = {s["nom"]: s for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE = {s["nom"]: float(s.get("objectif_mwh", 0)) for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE.setdefault("Déchèterie St Germain (SEV)", 22.5)
OBJECTIFS_PAR_SITE.setdefault("Déchèterie St Germain", 22.5)

TARIFS = {s["nom"]: float(s.get("tarif_eur_mwh", 95.0)) for s in SITES_REF.values()}
TARIFS.setdefault("Déchèterie St Germain (SEV)", 95.0)
TARIFS.setdefault("Déchèterie St Germain", 95.0)

st.set_page_config(page_title="Suivi Installations PV · Mauges Énergies", page_icon="⚡", layout="wide")


def fmt(x, nd=0):
    return f"{x:,.{nd}f}".replace(",", "\u00a0").replace(".", ",")


def _get_secret(key: str, default=None):
    try:
        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return os.getenv(key, default)


def _libelle_meteo_wmo(code) -> str:
    """Traduit un code météo WMO Open-Meteo en libellé français avec icône."""
    if code is None or pd.isna(code):
        return "🌤️ Conditions variables"
    c = int(code)
    if c == 0:
        return "☀️ Ciel dégagé"
    if c in (1, 2):
        return "⛅ Éclaircies"
    if c == 3:
        return "☁️ Ciel couvert"
    if c in (45, 48):
        return "🌫️ Brouillard"
    if c in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return "🌧️ Pluie / Averses"
    if c in (71, 73, 75, 77, 85, 86):
        return "❄️ Neige"
    if c in (95, 96, 99):
        return "⛈️ Orage"
    return "🌤️ Conditions variables"


@st.cache_data(ttl=3600)
def get_donnees_meteo():
    """Récupère l'irradiance solaire (W/m² horaire et kWh/m² journalier) via Open-Meteo (sans clé API)."""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": MAUGES_LAT,
        "longitude": MAUGES_LON,
        "hourly": "shortwave_radiation,cloud_cover,temperature_2m",
        "daily": "weather_code,shortwave_radiation_sum,sunshine_duration,temperature_2m_max",
        "past_days": 61,
        "forecast_days": 1,
        "timezone": "Europe/Paris",
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        payload = resp.json()

        h = payload.get("hourly") or {}
        df_h = pd.DataFrame({
            "time": pd.to_datetime(h.get("time", [])),
            "irradiance_wm2": pd.to_numeric(h.get("shortwave_radiation", []), errors="coerce"),
            "nuages_pct": pd.to_numeric(h.get("cloud_cover", []), errors="coerce"),
            "temp_c": pd.to_numeric(h.get("temperature_2m", []), errors="coerce"),
        })
        if not df_h.empty:
            df_h["date_str"] = df_h["time"].dt.strftime("%Y-%m-%d")
            df_h["heure"] = df_h["time"].dt.strftime("%H:%M")

        d = payload.get("daily") or {}
        df_d = pd.DataFrame({
            "date": pd.to_datetime(d.get("time", [])),
            "weather_code": d.get("weather_code", []),
            "irrad_mj_m2": pd.to_numeric(d.get("shortwave_radiation_sum", []), errors="coerce"),
            "soleil_sec": pd.to_numeric(d.get("sunshine_duration", []), errors="coerce"),
            "temp_max_c": pd.to_numeric(d.get("temperature_2m_max", []), errors="coerce"),
        })
        if not df_d.empty:
            # 1 kWh/m² = 3,6 MJ/m²
            df_d["irrad_kwh_m2"] = (df_d["irrad_mj_m2"] / 3.6).round(2)
            df_d["soleil_h"] = (df_d["soleil_sec"] / 3600.0).round(1)
            df_d["meteo_label"] = df_d["weather_code"].apply(_libelle_meteo_wmo)

        return {"hourly": df_h, "daily": df_d}
    except Exception:
        return None


@st.cache_data(ttl=600)
def load_data():
    frames = []
    if DB_PATH.exists():
        with closing(sqlite3.connect(DB_PATH)) as conn:
            frames.append(
                pd.read_sql_query("SELECT * FROM production_journaliere", conn, parse_dates=["date"])
            )
    if RELEVES_MANUELS_PATH.exists():
        try:
            df_man = pd.read_csv(RELEVES_MANUELS_PATH, sep=";", parse_dates=["date"])
            df_man["source"] = "manuel"
            frames.append(df_man)
        except Exception:
            pass
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def perf_par_site(d):
    g = d.groupby("site", as_index=False).agg(
        kwh=("kwh_produits", "sum"),
        kwc=("kwc", "first"),
        jours=("date", "nunique"),
        date_min=("date", "min"),
        date_max=("date", "max"),
    )
    g["kwh_kwc"] = g["kwh"] / g["kwc"]
    g["kwh_kwc_j"] = g["kwh_kwc"] / g["jours"]
    return g


def attendu_prorata_kwh_kwc(annee: int, d_debut: pd.Timestamp, d_fin: pd.Timestamp, objectif_mwh: float, kwc: float) -> float:
    """Calcule le rendement spécifique attendu (kWh/kWc) au prorata exact des jours actifs de la centrale."""
    if objectif_mwh <= 0 or kwc <= 0 or pd.isna(d_debut) or pd.isna(d_fin):
        return 0.0
    poids_actif = 0.0
    for m in range(int(d_debut.month), int(d_fin.month) + 1):
        nb_jours_mois = calendar.monthrange(int(annee), m)[1]
        j_deb = int(d_debut.day) if m == int(d_debut.month) else 1
        j_fin = int(d_fin.day) if m == int(d_fin.month) else nb_jours_mois
        jours_actifs = max(0, j_fin - j_deb + 1)
        poids_actif += REPARTITION_MENSUELLE[m - 1] * (jours_actifs / nb_jours_mois)
    return (objectif_mwh * 1000.0 / kwc) * poids_actif


# =====================================================================
# FONCTIONS DE RÉCUPÉRATION EN DIRECT (FUSIONSOLAR MULTI-COMPTES & SMA)
# =====================================================================
FS_USER = _get_secret("FUSIONSOLAR_USER")
FS_PASS = _get_secret("FUSIONSOLAR_PASSWORD")
FS_USER_2 = _get_secret("FUSIONSOLAR_USER_2")
FS_PASS_2 = _get_secret("FUSIONSOLAR_PASSWORD_2")
FS_URL = "https://eu5.fusionsolar.huawei.com"


@st.cache_data(ttl=600)
def get_fusionsolar_live(target_date: date):
    """Interroge chaque compte FusionSolar en une seule session : courbe horaire, état santé et alarmes."""
    comptes = [(u, p) for u, p in [(FS_USER, FS_PASS), (FS_USER_2, FS_PASS_2)] if u and p]
    if not comptes:
        return {
            "courbe": pd.DataFrame(),
            "etats_stations": {},
            "alarmes": [],
            "erreurs_comptes": ["Identifiants FusionSolar introuvables dans les secrets Streamlit."],
            "verif_ok": False,
            "erreur": "Identifiants FusionSolar introuvables dans les secrets Streamlit.",
        }

    lignes = []
    etats_stations = {}
    alarmes_fs = []
    erreurs_comptes = []
    verif_ok = False

    ts = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=TZ)
    collect_time_ms = int(ts.timestamp() * 1000)
    now_dt = datetime.now(TZ)
    # Fenêtre de 29 jours pour rester strictement sous la limite de 30 jours imposée par getAlarmList
    begin_ms = int((now_dt - timedelta(days=29)).timestamp() * 1000)
    end_ms = int(now_dt.timestamp() * 1000)
    sev_labels = {1: "Critique", 2: "Majeure", 3: "Mineure", 4: "Avertissement"}

    for fs_u, fs_p in comptes:
        session = requests.Session()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            login_resp = session.post(
                f"{FS_URL}/thirdData/login",
                headers=headers,
                json={"userName": fs_u, "systemCode": fs_p},
                timeout=15,
            )
            login_data = login_resp.json()
            token = (
                login_resp.headers.get("xsrf-token")
                or login_resp.headers.get("X-SRX-TOKEN")
                or session.cookies.get("XSRF-TOKEN")
            )
            if not login_data.get("success") or not token:
                if login_data.get("failCode") == 407:
                    erreurs_comptes.append(f"Limite de fréquence atteinte sur Huawei ({fs_u}), réessayez dans quelques minutes.")
                else:
                    erreurs_comptes.append(f"Connexion refusée par Huawei ({fs_u}).")
                continue

            auth_headers = {**headers, "X-SRX-TOKEN": token, "xsrf-token": token}
            dev_resp = session.post(
                f"{FS_URL}/thirdData/getStationList",
                headers=auth_headers,
                json={},
                timeout=15,
            )
            dev_data = dev_resp.json().get("data")
            if isinstance(dev_data, list):
                stations = dev_data
            elif isinstance(dev_data, dict):
                stations = dev_data.get("list") or []
            else:
                stations = []

            stations_map = {}
            for s in stations:
                code = s.get("plantCode") or s.get("stationCode")
                nom = s.get("plantName") or s.get("stationName") or ""
                key = match_site(nom)
                if key and code:
                    stations_map[code] = SITES_REF[key]["nom"]

            if not stations_map:
                continue

            codes_str = ",".join(stations_map.keys())

            # A. État temps réel des centrales (1: déconnectée, 2: en défaut, 3: saine)
            try:
                real_resp = session.post(
                    f"{FS_URL}/thirdData/getStationRealKpi",
                    headers=auth_headers,
                    json={"stationCodes": codes_str},
                    timeout=15,
                )
                real_json = real_resp.json()
                if real_json.get("success") or real_json.get("failCode", 0) == 0:
                    real_data = real_json.get("data") or []
                    real_items = real_data if isinstance(real_data, list) else (real_data.get("list") or [])
                    for item in real_items:
                        code = item.get("stationCode") or item.get("plantCode")
                        site_nom = stations_map.get(code)
                        if not site_nom:
                            continue
                        data_map = item.get("dataItemMap") or {}
                        raw_state = data_map.get("real_health_state")
                        health_state = None
                        if raw_state is not None and str(raw_state).strip() != "":
                            try:
                                health_state = int(float(str(raw_state).strip()))
                            except (TypeError, ValueError):
                                health_state = None
                        raw_day = data_map.get("day_power")
                        day_power = None
                        if raw_day is not None and str(raw_day).strip() != "":
                            try:
                                day_power = float(raw_day)
                            except (TypeError, ValueError):
                                day_power = None
                        etats_stations[site_nom] = {
                            "code": code,
                            "health_state": health_state,
                            "day_power_kwh": day_power,
                        }
                    verif_ok = True
                else:
                    erreurs_comptes.append(f"État temps réel indisponible ({fs_u}).")
            except Exception as e:
                erreurs_comptes.append(f"Erreur état temps réel ({fs_u}) : {e}")

            # B. Alarmes actives des 29 derniers jours (non bloquant si refusé par l'API)
            try:
                alarm_resp = session.post(
                    f"{FS_URL}/thirdData/getAlarmList",
                    headers=auth_headers,
                    json={
                        "stationCodes": codes_str,
                        "beginTime": begin_ms,
                        "endTime": end_ms,
                        "language": "fr_FR",
                    },
                    timeout=15,
                )
                alarm_json = alarm_resp.json()
                if alarm_json.get("success") or alarm_json.get("failCode", 0) == 0:
                    alarm_data = alarm_json.get("data") or []
                    alarm_items = alarm_data if isinstance(alarm_data, list) else (alarm_data.get("list") or [])
                    for al in alarm_items:
                        raw_status = al.get("status")
                        try:
                            status_int = int(raw_status) if raw_status is not None else 1
                        except (TypeError, ValueError):
                            status_int = 1
                        # 1: non traitée (active), 2: acquittée, 3: en cours de traitement
                        if status_int not in (1, 2, 3):
                            continue
                        code = al.get("stationCode") or al.get("plantCode")
                        site_nom = stations_map.get(code) or al.get("stationName") or str(code)
                        raw_lev = al.get("lev")
                        try:
                            lev_int = int(raw_lev) if raw_lev is not None else 4
                        except (TypeError, ValueError):
                            lev_int = 4
                        alarmes_fs.append({
                            "source": "FusionSolar",
                            "site": site_nom,
                            "type": "alarme",
                            "equipement": al.get("devName") or "Centrale",
                            "message": al.get("alarmName") or "Alarme active",
                            "severite": sev_labels.get(lev_int, f"Niveau {lev_int}"),
                            "lev": lev_int,
                        })
            except Exception:
                pass

            # C. Courbe horaire du jour
            kpi_resp = session.post(
                f"{FS_URL}/thirdData/getKpiStationHour",
                headers=auth_headers,
                json={"stationCodes": codes_str, "collectTime": collect_time_ms},
                timeout=15,
            )
            kpi_data = kpi_resp.json().get("data") or []
            kpi_items = kpi_data if isinstance(kpi_data, list) else (kpi_data.get("list") or [])
            for item in kpi_items:
                code = item.get("stationCode") or item.get("plantCode")
                site_nom = stations_map.get(code, code)
                data_map = item.get("dataItemMap") or {}
                collect_dt = datetime.fromtimestamp(item.get("collectTime", 0) / 1000, tz=TZ)
                puissance = data_map.get("inverter_power") or data_map.get("active_power") or 0.0
                lignes.append({
                    "site": site_nom,
                    "heure": collect_dt.strftime("%H:%M"),
                    "puissance_kw": float(puissance),
                })
        except Exception as e:
            erreurs_comptes.append(f"Erreur de communication ({fs_u}) : {e}")

    df_courbe = pd.DataFrame(lignes) if lignes else pd.DataFrame()
    erreur_msg = " | ".join(erreurs_comptes) if (not lignes and erreurs_comptes) else (
        None if lignes else "Aucune mesure horaire retournée par Huawei pour cette journée."
    )
    return {
        "courbe": df_courbe,
        "etats_stations": etats_stations,
        "alarmes": alarmes_fs,
        "erreurs_comptes": erreurs_comptes,
        "verif_ok": verif_ok,
        "erreur": erreur_msg,
    }


@st.cache_data(ttl=300)
def get_alarmes_sma():
    """Vérifie les états d'équipements remontés dans sma_live.json."""
    alarmes = []
    if SMA_LIVE_PATH.exists():
        try:
            sma_data = json.loads(SMA_LIVE_PATH.read_text(encoding="utf-8"))
            for s_key, site_info in sma_data.get("sites", {}).items():
                nom_site = SITES_REF[s_key]["nom"] if s_key in SITES_REF else site_info.get("nom", s_key)
                for eq in site_info.get("equipements", []):
                    if eq.get("etat") not in (307, None):
                        alarmes.append({
                            "source": "SMA",
                            "site": nom_site,
                            "type": "defaut",
                            "equipement": eq.get("nom") or "Équipement SMA",
                            "message": f"Code état SMA {eq.get('etat')}",
                            "severite": "Défaut",
                            "lev": 1,
                        })
        except Exception:
            pass
    return alarmes


def construire_alertes_parc(fs_live: dict, alarmes_sma: list) -> list:
    """Agrège les déconnexions/défauts FusionSolar, les alarmes actives et les alertes SMA."""
    alertes = []
    etats = fs_live.get("etats_stations", {})
    df_c = fs_live.get("courbe")

    # Filet de sécurité si Huawei ne renvoie pas real_health_state mais que >= 2 sites produisent
    sites_actifs_jour = set()
    if df_c is not None and not df_c.empty:
        sites_actifs_jour = set(df_c.loc[df_c["puissance_kw"] >= 2.0, "site"].unique())

    for site_nom, info in etats.items():
        if not SITE_CFG_PAR_NOM.get(site_nom, {}).get("en_service", True):
            continue
        state = info.get("health_state")
        day_p = info.get("day_power_kwh")
        detail_jour = f" · {fmt(day_p, 2)} kWh aujourd'hui" if day_p is not None else ""

        if state == 1:
            alertes.append({
                "source": "FusionSolar",
                "site": site_nom,
                "type": "deconnectee",
                "equipement": "Centrale",
                "message": f"Déconnectée (hors ligne{detail_jour})",
                "severite": "Critique",
                "lev": 1,
            })
        elif state == 2:
            alertes.append({
                "source": "FusionSolar",
                "site": site_nom,
                "type": "defaut",
                "equipement": "Centrale",
                "message": f"En défaut technique ({detail_jour.lstrip(' · ') or 'à vérifier sur FusionSolar'})",
                "severite": "Majeure",
                "lev": 1,
            })
        elif state is None and len(sites_actifs_jour) >= 2 and site_nom not in sites_actifs_jour:
            alertes.append({
                "source": "FusionSolar",
                "site": site_nom,
                "type": "sans_donnees",
                "equipement": "Centrale",
                "message": "Aucune production remontée alors que les autres centrales produisent",
                "severite": "Avertissement",
                "lev": 2,
            })

    alertes.extend(fs_live.get("alarmes", []))
    alertes.extend(alarmes_sma)
    return alertes


def declencher_collecte_github():
    """Envoie un ordre workflow_dispatch à GitHub Actions pour lancer la collecte."""
    gh_token = _get_secret("GITHUB_TOKEN")
    gh_repo = _get_secret("GITHUB_REPO", "Nicolascartigny/ombrieres-pv-dashboard")
    if not gh_token:
        return False, "Secret `GITHUB_TOKEN` absent (seules les données FusionSolar ont été actualisées)."

    url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/collecte.yml/dispatches"
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        resp = requests.post(url, headers=headers, json={"ref": "main"}, timeout=10)
        if resp.status_code == 204:
            return True, "Collecte lancée sur GitHub (~1 min 30 s). Actualisez ensuite la page (F5)."
        return False, f"Erreur GitHub Actions ({resp.status_code}) : {resp.text[:150]}"
    except Exception as e:
        return False, f"Impossible de joindre GitHub : {e}"


# =====================================================================
# INTERFACE PRINCIPALE
# =====================================================================
nb_ombrieres = sum(1 for s in SITES_REF.values() if s.get("categorie", "Ombrière") == "Ombrière")
nb_toitures = sum(1 for s in SITES_REF.values() if s.get("categorie") == "Toiture")
nb_en_service = sum(1 for s in SITES_REF.values() if s.get("en_service", True))
kwc_parc = sum(float(s.get("kwc", 0)) for s in SITES_REF.values()) or PUISSANCE_ANNONCEE_KWC

st.title("⚡ Suivi & performance des installations photovoltaïques")
st.caption(
    f"Mauges Énergies · {len(SITES_REF)} sites ({nb_ombrieres} ombrières + {nb_toitures} toitures, "
    f"dont {nb_en_service} en service) · {fmt(kwc_parc, 1)} kWc"
)

df_all = load_data()
if df_all.empty:
    st.warning("Aucune donnée. Lancez d'abord python collect_data.py (mode démonstration sans identifiants).")
    st.stop()

df_all = df_all[df_all["site_key"].isin(SITES_REF)].copy()
df_all["site"] = df_all["site_key"].map(lambda k: SITES_REF[k]["nom"])
df_all["kwc"] = df_all["site_key"].map(lambda k: float(SITES_REF[k]["kwc"]))

meteo = get_donnees_meteo()

with st.spinner("Vérification de l'état en direct des centrales..."):
    fs_live = get_fusionsolar_live(date.today())
alertes_parc = construire_alertes_parc(fs_live, get_alarmes_sma())

# --- BARRE LATÉRALE ---
with st.sidebar:
    if LOGO_PATH.exists():
        st.image(str(LOGO_PATH), width="stretch")

    annees = sorted(df_all["date"].dt.year.unique(), reverse=True)
    annee = st.selectbox("Année", annees)

    st.divider()
    st.subheader("📍 Périmètre géographique")

    ombrieres_triees = sorted(
        [s for s in SITES_REF.values() if s.get("categorie", "Ombrière") == "Ombrière"],
        key=lambda s: (-float(s.get("kwc", 0)), s["nom"]),
    )
    toitures_triees = sorted(
        [s for s in SITES_REF.values() if s.get("categorie") == "Toiture"],
        key=lambda s: (-float(s.get("kwc", 0)), s["nom"]),
    )
    options_perimetre = (
        ["Tous les sites"]
        + [s["nom"] for s in ombrieres_triees]
        + [s["nom"] for s in toitures_triees]
    )

    def _label_perimetre(opt: str) -> str:
        if opt == "Tous les sites":
            return "🌐 Vue globale (Tous les sites)"
        cat = SITE_CFG_PAR_NOM.get(opt, {}).get("categorie", "Ombrière")
        icone = "🏢" if cat == "Toiture" else "⚡"
        h_state = fs_live.get("etats_stations", {}).get(opt, {}).get("health_state")
        if h_state == 1:
            return f"{icone} {opt} · 🔴 hors ligne"
        if h_state == 2:
            return f"{icone} {opt} · ⚠️ défaut"
        return f"{icone} {opt}"

    site_choisi = st.radio(
        "Périmètre",
        options_perimetre,
        format_func=_label_perimetre,
        label_visibility="collapsed",
    )

    st.divider()

    if st.button("🔄 Rafraîchir les données API", width="stretch", type="primary"):
        st.cache_data.clear()
        ok_gh, msg_gh = declencher_collecte_github()
        st.session_state["refresh_status"] = (ok_gh, msg_gh)
        st.rerun()

    if "refresh_status" in st.session_state:
        ok_gh, msg_gh = st.session_state.pop("refresh_status")
        if ok_gh:
            st.success(msg_gh)
        else:
            st.info(msg_gh)

# --- FILTRAGE DYNAMIQUE ---
df_annee_parc = df_all[df_all["date"].dt.year == annee].copy()
df = df_all[df_all["site"] == site_choisi].copy() if site_choisi != "Tous les sites" else df_all.copy()

dfy = df[df["date"].dt.year == annee]
sites_actifs = dfy["site"].unique() if not dfy.empty else []

# --- KPI & MAINTENANCE (si données historiques présentes) ---
if not dfy.empty:
    objectif_annuel_mwh = sum(OBJECTIFS_PAR_SITE.get(site, 0) for site in sites_actifs)
    OBJECTIF_ANNUEL_KWH = objectif_annuel_mwh * 1000

    df_ytd_global = (
        dfy.groupby("site", as_index=False)["kwh_produits"]
        .sum()
        .sort_values("kwh_produits", ascending=False)
    )
    ordre_sites = df_ytd_global["site"].tolist()

    if (dfy["source"] == "mock").any():
        st.info("Données de démonstration (mode MOCK) : renseignez les identifiants API pour les données réelles.")

    dernier_jour = dfy["date"].max()
    veille = dernier_jour - timedelta(days=1)

    jour_df = dfy[dfy["date"] == dernier_jour]
    veille_df = dfy[dfy["date"] == veille]
    prod_jour = jour_df["kwh_produits"].sum()
    prod_veille = veille_df["kwh_produits"].sum()
    delta_jour = prod_jour - prod_veille

    mois_courant = dernier_jour.month
    mois_df = dfy[dfy["date"].dt.month == mois_courant]
    prod_mois = mois_df["kwh_produits"].sum()

    mois_prec_df = dfy[dfy["date"].dt.month == (mois_courant - 1)] if mois_courant > 1 else pd.DataFrame()
    prod_mois_prec = mois_prec_df["kwh_produits"].sum() if not mois_prec_df.empty else 0.0
    delta_mois_mwh = (prod_mois - prod_mois_prec) / 1000

    total_annee = dfy["kwh_produits"].sum()
    taux = (total_annee / OBJECTIF_ANNUEL_KWH) if OBJECTIF_ANNUEL_KWH > 0 else 0.0

    mois_df_rev = mois_df.assign(
        rev=(mois_df["kwh_produits"] / 1000) * mois_df["site"].map(lambda s: TARIFS.get(s, 95.0))
    )
    rev_mois = mois_df_rev["rev"].sum()
    if not mois_prec_df.empty:
        mois_prec_rev = mois_prec_df.assign(
            rev=(mois_prec_df["kwh_produits"] / 1000) * mois_prec_df["site"].map(lambda s: TARIFS.get(s, 95.0))
        )
        rev_mois_prec = mois_prec_rev["rev"].sum()
    else:
        rev_mois_prec = 0.0
    delta_rev_mois = rev_mois - rev_mois_prec

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric(
        f"Prod. du jour ({dernier_jour:%d/%m})",
        f"{fmt(prod_jour)} kWh",
        f"{'+' if delta_jour >= 0 else ''}{fmt(delta_jour)} kWh",
    )
    k2.metric(
        f"Prod. de {MOIS[mois_courant - 1].lower()}",
        f"{fmt(prod_mois / 1000, 1)} MWh",
        f"{'+' if delta_mois_mwh >= 0 else ''}{fmt(delta_mois_mwh, 1)} MWh",
    )
    k3.metric(
        "Prod. de l'année",
        f"{fmt(total_annee / 1000, 1)} MWh",
    )
    k4.metric(
        f"Rémunération ({MOIS[mois_courant - 1].lower()})",
        f"{fmt(rev_mois)} €",
        f"{'+' if delta_rev_mois >= 0 else ''}{fmt(delta_rev_mois)} €",
    )
    k5.metric(
        "Taux de réalisation",
        f"{fmt(taux * 100, 1)} %",
        f"{fmt(total_annee / 1000, 1)} / {fmt(objectif_annuel_mwh, 0)} MWh",
    )

    alertes_affichees = (
        alertes_parc
        if site_choisi == "Tous les sites"
        else [a for a in alertes_parc if a["site"] == site_choisi]
    )
    erreurs_fs = fs_live.get("erreurs_comptes", [])
    est_fs_actif = (
        site_choisi == "Tous les sites"
        or (
            SITE_CFG_PAR_NOM.get(site_choisi, {}).get("fabricant") == "fusionsolar"
            and SITE_CFG_PAR_NOM.get(site_choisi, {}).get("en_service", True)
        )
    )

    if alertes_affichees:
        critiques = [a for a in alertes_affichees if a["type"] in ("deconnectee", "defaut") or a.get("lev", 4) <= 2]
        lignes_al = [f"- **{a['site']}** ({a['equipement']}) — {a['message']}" for a in alertes_affichees]
        entete = (
            f"🚨 **Attention : {len(alertes_affichees)} alerte(s) / déconnexion(s) active(s)**\n\n"
            if critiques
            else f"⚠️ **{len(alertes_affichees)} avertissement(s) actif(s)**\n\n"
        )
        if len(lignes_al) <= 4:
            if critiques:
                st.error(entete + "\n".join(lignes_al))
            else:
                st.warning(entete + "\n".join(lignes_al))
        else:
            if critiques:
                st.error(entete + "\n".join(lignes_al[:3]))
            else:
                st.warning(entete + "\n".join(lignes_al[:3]))
            with st.expander(f"Voir les {len(lignes_al)} alertes en détail"):
                st.markdown("\n".join(lignes_al))
    elif est_fs_actif and (not fs_live.get("verif_ok") or erreurs_fs):
        detail_err = " · ".join(erreurs_fs) if erreurs_fs else "Réponse FusionSolar incomplète."
        st.warning(
            f"⚠️ **État du parc :** Vérification FusionSolar indisponible ou partielle ({detail_err}). "
            "Seules les alertes SMA ont pu être confirmées."
        )
    else:
        if site_choisi == "Tous les sites":
            st.success("✅ **État du parc :** Toutes les centrales et onduleurs surveillés sont en ligne (aucun défaut ni déconnexion actif).")
        else:
            st.success(f"✅ **État du site :** **{site_choisi}** est en ligne (aucun défaut actif).")

    # --- DIAGNOSTIC MÉTÉO & RATIO DE PERFORMANCE (PR) ---
    if meteo and not meteo["daily"].empty:
        jours_complets = dfy[dfy["date"].dt.date < date.today()]["date"]
        jour_diag = jours_complets.max() if not jours_complets.empty else dernier_jour
        meteo_j = meteo["daily"][meteo["daily"]["date"].dt.date == jour_diag.date()]

        if not meteo_j.empty:
            m_row = meteo_j.iloc[0]
            irrad_j = float(m_row["irrad_kwh_m2"])
            soleil_j = float(m_row["soleil_h"])
            cond_j = m_row["meteo_label"]

            diag_df = dfy[dfy["date"] == jour_diag].copy()
            diag_df["rendement_kwc"] = diag_df["kwh_produits"] / diag_df["kwc"]
            diag_df["pr_pct"] = (diag_df["rendement_kwc"] / irrad_j * 100.0) if irrad_j >= 0.25 else None

            parc_j = df_annee_parc[df_annee_parc["date"] == jour_diag].copy()
            parc_j["rendement_kwc"] = parc_j["kwh_produits"] / parc_j["kwc"]
            mediane_parc_kwc = float(parc_j["rendement_kwc"].median()) if not parc_j.empty else 0.0

            anomalies_meteo = []
            for _, r in diag_df.iterrows():
                pr_val = r["pr_pct"]
                ecart_pairs = (r["rendement_kwc"] / mediane_parc_kwc) if mediane_parc_kwc > 0.15 else 1.0
                if (pr_val is not None and irrad_j >= 0.8 and pr_val < 50.0) or (
                    mediane_parc_kwc > 0.20 and ecart_pairs < 0.60
                ):
                    anomalies_meteo.append(r["site"])

            pr_moyen_jour = (
                (diag_df["kwh_produits"].sum() / diag_df["kwc"].sum()) / irrad_j * 100.0
                if irrad_j >= 0.25
                else None
            )
            txt_pr = f" · Ratio de performance (PR) : **{fmt(pr_moyen_jour, 0)} %**" if pr_moyen_jour is not None else ""

            if anomalies_meteo:
                st.warning(
                    f"⚠️ **Diagnostic météo ({jour_diag:%d/%m})** — {cond_j} "
                    f"(**{fmt(irrad_j, 2)} kWh/m²**, **{fmt(soleil_j, 1)} h** de soleil){txt_pr} : "
                    f"baisse anormale détectée sur **{', '.join(anomalies_meteo)}** par rapport à l'ensoleillement et aux autres sites."
                )
            else:
                st.info(
                    f"🌤️ **Diagnostic météo ({jour_diag:%d/%m})** — {cond_j} "
                    f"(**{fmt(irrad_j, 2)} kWh/m²**, **{fmt(soleil_j, 1)} h** de soleil){txt_pr} : "
                    "production cohérente avec l'ensoleillement du jour (aucune anomalie technique détectée)."
                )

            if site_choisi == "Tous les sites" and len(diag_df) > 1:
                with st.expander(f"Détail performance vs ensoleillement par centrale ({jour_diag:%d/%m/%Y})"):
                    tab_diag = diag_df[["site", "kwh_produits", "kwc", "rendement_kwc", "pr_pct"]].copy()
                    tab_diag["Irradiation (kWh/m²)"] = irrad_j
                    tab_diag["Diagnostic"] = tab_diag["site"].apply(
                        lambda s: "⚠️ À vérifier" if s in anomalies_meteo else "✅ Cohérent météo"
                    )
                    tab_diag = tab_diag.sort_values("rendement_kwc", ascending=False)
                    tab_diag["kwh_produits"] = tab_diag["kwh_produits"].round(1)
                    tab_diag["rendement_kwc"] = tab_diag["rendement_kwc"].round(2)
                    if tab_diag["pr_pct"].notna().any():
                        tab_diag["pr_pct"] = tab_diag["pr_pct"].round(0)
                    tab_diag = tab_diag.rename(columns={
                        "site": "Centrale",
                        "kwh_produits": "Production (kWh)",
                        "kwc": "Puissance (kWc)",
                        "rendement_kwc": "Rendement (kWh/kWc)",
                        "pr_pct": "Ratio PR (%)",
                    })
                    st.dataframe(tab_diag, width="stretch", hide_index=True)

    # Distinction nette entre les sites non encore mis en service et ceux en attente d'API
    sites_non_mes = [
        s["nom"] for s in SITES_REF.values()
        if not s.get("en_service", True) and s["nom"] not in sites_actifs
    ]
    sites_attente_api = [
        s["nom"] for s in SITES_REF.values()
        if s.get("en_service", True) and not s.get("api_active", True) and s["nom"] not in sites_actifs
    ]
    if site_choisi == "Tous les sites" and (sites_non_mes or sites_attente_api):
        lignes_statut = []
        if sites_non_mes:
            lignes_statut.append(f"⏳ **En attente de mise en service Enedis :** {', '.join(sites_non_mes)}")
        if sites_attente_api:
            lignes_statut.append(f"🔌 **En service, en attente de raccordement API :** {', '.join(sites_attente_api)}")
        st.info("\n\n".join(lignes_statut))

    st.divider()
else:
    cfg_vide = SITE_CFG_PAR_NOM.get(site_choisi, {})
    fab = cfg_vide.get("fabricant", "").upper()
    if cfg_vide:
        f1, f2, f3, f4 = st.columns(4)
        f1.metric("Type d'installation", cfg_vide.get("categorie", "Ombrière"))
        f2.metric("Puissance installée", f"{fmt(float(cfg_vide.get('kwc', 0)), 1)} kWc")
        f3.metric("Objectif annuel", f"{fmt(float(cfg_vide.get('objectif_mwh', 0)), 1)} MWh")
        f4.metric("Tarif de valorisation", f"{fmt(float(cfg_vide.get('tarif_eur_mwh', 95.0)), 1)} €/MWh")

    if cfg_vide and not cfg_vide.get("en_service", True):
        detail = cfg_vide.get(
            "statut_detail",
            "En attente de mise en service auprès d'Enedis.",
        )
        st.info(
            f"⏳ **{site_choisi}** — Installation **pas encore en service**.\n\n"
            f"{detail}"
        )
        st.stop()
    elif cfg_vide and not cfg_vide.get("api_active", True):
        st.info(
            f"🔌 **{site_choisi}** — Installation **en service** (supervision **{fab}**).\n\n"
            f"La remontée automatique est en attente des clés API {fab}."
        )
        st.stop()
    elif cfg_vide:
        st.info(
            f"ℹ️ **{site_choisi}** est bien raccordée à l'API **{fab}** (courbe en direct ci-dessous). "
            "L'historique journalier sera chargé lors de la prochaine exécution de la collecte GitHub Actions."
        )
        st.divider()
    else:
        st.info(f"Aucune donnée enregistrée en base pour **{site_choisi}** sur l'année **{annee}**.")
        st.stop()

# ---------------------------------------------------------------- 1. Graphique en Direct
col_titre_dir, col_mode_dir, col_opt_dir = st.columns([2.1, 1.6, 1.3])
with col_mode_dir:
    mode_direct = st.radio(
        "Affichage puissance en direct",
        ["Relative (kW/kWc)", "Brute (kW)"],
        index=0,
        horizontal=True,
        label_visibility="collapsed",
    )
mode_relatif = mode_direct.startswith("Relative")
with col_titre_dir:
    titre_direct = "⚡ Puissance relative en direct (Aujourd'hui)" if mode_relatif else "⚡ Puissance en direct (Aujourd'hui)"
    st.subheader(titre_direct)
with col_opt_dir:
    afficher_meteo_direct = st.toggle("☀️ Afficher l'ensoleillement (W/m²)", value=True)

df_direct = fs_live["courbe"].copy()
direct_err = fs_live["erreur"]

sma_updated_label = None
if SMA_LIVE_PATH.exists():
    try:
        sma_data = json.loads(SMA_LIVE_PATH.read_text(encoding="utf-8"))
        if sma_data.get("updated_at", "").startswith(date.today().isoformat()):
            sma_updated_label = sma_data["updated_at"][11:16]
            lignes_sma = []
            for s_key, site_info in sma_data.get("sites", {}).items():
                nom_site = SITES_REF[s_key]["nom"] if s_key in SITES_REF else site_info.get("nom", s_key)
                for pt in site_info.get("courbe_jour", []):
                    lignes_sma.append({
                        "site": nom_site,
                        "heure": str(pt["heure"]).strip(),
                        "puissance_kw": float(pt["puissance_kw"]),
                    })
            if lignes_sma:
                df_sma_dir = pd.DataFrame(lignes_sma)
                df_direct = (
                    pd.concat([df_direct, df_sma_dir], ignore_index=True)
                    if (df_direct is not None and not df_direct.empty)
                    else df_sma_dir
                )
    except Exception:
        pass

if SE_LIVE_PATH.exists():
    try:
        se_data = json.loads(SE_LIVE_PATH.read_text(encoding="utf-8"))
        if se_data.get("updated_at", "").startswith(date.today().isoformat()):
            lignes_se = []
            for s_key, site_info in se_data.get("sites", {}).items():
                nom_site = SITES_REF[s_key]["nom"] if s_key in SITES_REF else site_info.get("nom", s_key)
                for pt in site_info.get("courbe_jour", []):
                    lignes_se.append({
                        "site": nom_site,
                        "heure": str(pt["heure"]).strip(),
                        "puissance_kw": float(pt["puissance_kw"]),
                    })
            if lignes_se:
                df_se_dir = pd.DataFrame(lignes_se)
                df_direct = (
                    pd.concat([df_direct, df_se_dir], ignore_index=True)
                    if (df_direct is not None and not df_direct.empty)
                    else df_se_dir
                )
    except Exception:
        pass

if df_direct is not None and not df_direct.empty and site_choisi != "Tous les sites":
    df_direct = df_direct[df_direct["site"] == site_choisi]

if df_direct is not None and not df_direct.empty:
    df_direct = df_direct.groupby(["site", "heure"], as_index=False)["puissance_kw"].max()
    df_direct["heure_dt"] = pd.to_datetime(date.today().isoformat() + " " + df_direct["heure"])
    df_direct["kwc"] = df_direct["site"].map(
        lambda nom: float(SITE_CFG_PAR_NOM.get(nom, {}).get("kwc", 0) or 0)
    )
    df_direct["puissance_kw_kwc"] = df_direct.apply(
        lambda r: (r["puissance_kw"] / r["kwc"]) if r["kwc"] > 0 else None,
        axis=1,
    )
    df_direct["pct_crete"] = df_direct["puissance_kw_kwc"] * 100.0

    actifs_dir = df_direct[df_direct["puissance_kw"] > 0]
    if not actifs_dir.empty:
        h_debut = actifs_dir["heure_dt"].min() - pd.Timedelta(minutes=30)
        h_fin = actifs_dir["heure_dt"].max() + pd.Timedelta(minutes=30)
        df_direct = df_direct[(df_direct["heure_dt"] >= h_debut) & (df_direct["heure_dt"] <= h_fin)]
    else:
        h_debut = pd.Timestamp(f"{date.today().isoformat()} 07:00")
        h_fin = pd.Timestamp(f"{date.today().isoformat()} 20:00")
        df_direct = df_direct[(df_direct["heure_dt"] >= h_debut) & (df_direct["heure_dt"] <= h_fin)]

    df_direct = df_direct.sort_values(["heure_dt", "site"], ascending=[True, True])

if df_direct is not None and not df_direct.empty:
    df_meteo_h = pd.DataFrame()
    if afficher_meteo_direct and meteo and not meteo["hourly"].empty:
        now_local = datetime.now(TZ).replace(tzinfo=None)
        df_meteo_h = meteo["hourly"][
            (meteo["hourly"]["date_str"] == date.today().isoformat())
            & (meteo["hourly"]["time"] >= df_direct["heure_dt"].min())
            & (meteo["hourly"]["time"] <= max(df_direct["heure_dt"].max(), pd.Timestamp(now_local)))
        ].copy()

    fig_direct = make_subplots(specs=[[{"secondary_y": True}]])

    if not df_meteo_h.empty:
        fig_direct.add_trace(
            go.Scatter(
                x=df_meteo_h["time"],
                y=df_meteo_h["irradiance_wm2"],
                name="☀️ Ensoleillement (W/m²)",
                mode="lines",
                line=dict(color="rgba(250, 204, 21, 0.75)", width=2, dash="dot"),
                fill="tozeroy",
                fillcolor="rgba(250, 204, 21, 0.12)",
                customdata=df_meteo_h[["nuages_pct", "temp_c"]],
                hovertemplate=(
                    "☀️ Ensoleillement : %{y:.0f} W/m² "
                    "(nuages : %{customdata[0]:.0f} %, %{customdata[1]:.1f} °C)<extra></extra>"
                ),
            ),
            secondary_y=True,
        )

    sites_courbe = sorted(df_direct["site"].unique())
    for s_nom in sites_courbe:
        sub = df_direct[df_direct["site"] == s_nom]
        if mode_relatif:
            sub = sub[sub["puissance_kw_kwc"].notna()]
            if sub.empty:
                continue
            kwc_val = float(sub["kwc"].iloc[0])
            kwc_txt = fmt(kwc_val, 1 if (kwc_val % 1) else 0)
            fig_direct.add_trace(
                go.Scatter(
                    x=sub["heure_dt"],
                    y=sub["puissance_kw_kwc"],
                    name=s_nom,
                    mode="lines+markers",
                    line=dict(color=COULEURS.get(s_nom, "#10B981"), width=2.5),
                    marker=dict(size=5),
                    customdata=sub[["pct_crete", "puissance_kw"]],
                    hovertemplate=(
                        f"{s_nom} : %{{y:.2f}} kW/kWc "
                        f"(%{{customdata[0]:.1f}} % · %{{customdata[1]:.1f}} kW / {kwc_txt} kWc)<extra></extra>"
                    ),
                ),
                secondary_y=False,
            )
        else:
            fig_direct.add_trace(
                go.Scatter(
                    x=sub["heure_dt"],
                    y=sub["puissance_kw"],
                    name=s_nom,
                    mode="lines+markers",
                    line=dict(color=COULEURS.get(s_nom, "#10B981"), width=2.5),
                    marker=dict(size=5),
                    hovertemplate=f"{s_nom} : %{{y:.1f}} kW<extra></extra>",
                ),
                secondary_y=False,
            )

    fig_direct.update_xaxes(tickformat="%H:%M", hoverformat="%H:%M")
    if mode_relatif:
        if not df_meteo_h.empty:
            max_rel = float(df_direct["puissance_kw_kwc"].dropna().max()) if df_direct["puissance_kw_kwc"].notna().any() else 0.0
            max_irrad = float(df_meteo_h["irradiance_wm2"].dropna().max()) if df_meteo_h["irradiance_wm2"].notna().any() else 0.0
            # Échelles alignées : 1,00 kW/kWc correspond théoriquement à 1 000 W/m²
            top_rel = max(max_rel, max_irrad / 1000.0, 0.1) * 1.15
            fig_direct.update_yaxes(
                title_text="Puissance relative (kW/kWc)",
                secondary_y=False,
                range=[0, top_rel],
                tickformat=".2f",
            )
            fig_direct.update_yaxes(
                title_text="Ensoleillement (W/m²)",
                secondary_y=True,
                range=[0, top_rel * 1000.0],
                showgrid=False,
            )
        else:
            fig_direct.update_yaxes(
                title_text="Puissance relative (kW/kWc)",
                secondary_y=False,
                rangemode="tozero",
                tickformat=".2f",
            )
    else:
        fig_direct.update_yaxes(title_text="Puissance (kW)", secondary_y=False, rangemode="tozero")
        if not df_meteo_h.empty:
            fig_direct.update_yaxes(
                title_text="Ensoleillement (W/m²)",
                secondary_y=True,
                rangemode="tozero",
                showgrid=False,
            )
    fig_direct.update_layout(
        margin=dict(t=30, b=10),
        legend=dict(orientation="h", y=-0.25, title=None),
        hovermode="x unified",
    )
    st.plotly_chart(fig_direct, width="stretch")

    note_direct = "Données FusionSolar (pas horaire, délai 1 à 2 h) et SMA ennexOS (pas 15 min)."
    if sma_updated_label:
        note_direct += f" Dernier relevé SMA à {sma_updated_label}."
    if mode_relatif:
        note_direct += (
            " Puissance relative (kW/kWc) = puissance ÷ kWc installé (0,30 kW/kWc = 30 % de capacité ; "
            "équivaut numériquement aux kWh/kWc sur un pas d'une heure)."
        )
        if not df_meteo_h.empty:
            note_direct += " Échelles alignées : 1,00 kW/kWc ↔ 1 000 W/m²."
    if not df_meteo_h.empty:
        dernier_pt_m = df_meteo_h.dropna(subset=["irradiance_wm2"]).iloc[-1]
        note_direct += (
            f" Météo locale ({dernier_pt_m['heure']}) : {dernier_pt_m['irradiance_wm2']:.0f} W/m², "
            f"couverture nuageuse {dernier_pt_m['nuages_pct']:.0f} %, {dernier_pt_m['temp_c']:.1f} °C."
        )
    st.caption(note_direct)
else:
    msg = direct_err or "Aucune mesure disponible pour le périmètre sélectionné aujourd'hui."
    st.info(f"Les données horaires en direct sont indisponibles pour le moment. {msg}")

if dfy.empty:
    st.stop()

st.divider()

# ---------------------------------------------------------------- 2 & 3. Vue globale vs Fiche site
if site_choisi == "Tous les sites":
    g2, g3 = st.columns(2)
    with g2:
        st.subheader("Performance spécifique par site")
        perf = perf_par_site(dfy).sort_values("kwh_kwc", ascending=False).copy()
        perf["attendu_kwc"] = perf.apply(
            lambda r: attendu_prorata_kwh_kwc(
                annee,
                r["date_min"],
                r["date_max"],
                OBJECTIFS_PAR_SITE.get(r["site"], 0.0),
                r["kwc"],
            ),
            axis=1,
        )
        perf["ecart_pct"] = perf.apply(
            lambda r: ((r["kwh_kwc"] - r["attendu_kwc"]) / r["attendu_kwc"] * 100.0) if r["attendu_kwc"] > 0 else 0.0,
            axis=1,
        )
        perf["periode_label"] = perf.apply(
            lambda r: f"{r['date_min']:%d/%m} → {r['date_max']:%d/%m}",
            axis=1,
        )

        fig2 = go.Figure()
        fig2.add_trace(go.Bar(
            x=perf["site"],
            y=perf["attendu_kwc"],
            name="Attendu (prorata période active)",
            marker_color="rgba(148, 163, 184, 0.50)",
            text=perf["attendu_kwc"].apply(lambda x: f"{fmt(x, 0)}" if x > 0 else ""),
            textposition="inside",
            insidetextanchor="middle",
            textfont=dict(color="#E2E8F0", size=11),
            customdata=perf[["periode_label", "ecart_pct"]],
            hovertemplate="<b>%{x}</b><br>Attendu (%{customdata[0]}) : %{y:.0f} kWh/kWc<extra></extra>",
        ))
        fig2.add_trace(go.Bar(
            x=perf["site"],
            y=perf["kwh_kwc"],
            name="Réel cumulé",
            marker_color=[COULEURS.get(s, "#10B981") for s in perf["site"]],
            text=perf.apply(
                lambda r: f"{fmt(r['kwh_kwc'], 0)}<br>({('+' if r['ecart_pct'] >= 0 else '')}{fmt(r['ecart_pct'], 0)} %)",
                axis=1,
            ),
            textposition="outside",
            textfont=dict(size=11),
            customdata=perf[["periode_label", "attendu_kwc", "ecart_pct"]],
            hovertemplate=(
                "<b>%{x}</b><br>"
                "Réel (%{customdata[0]}) : %{y:.0f} kWh/kWc<br>"
                "Attendu sur la période : %{customdata[1]:.0f} kWh/kWc (%{customdata[2]:+.1f} %)"
                "<extra></extra>"
            ),
        ))
        y_max_perf = max(perf["kwh_kwc"].max(), perf["attendu_kwc"].max()) * 1.18
        fig2.update_layout(
            barmode="group",
            yaxis_title="kWh / kWc",
            yaxis=dict(range=[0, y_max_perf]),
            margin=dict(t=30, b=10),
            legend=dict(orientation="h", y=-0.28, title=None),
            hovermode="x unified",
        )
        st.plotly_chart(fig2, width="stretch")
        st.caption(
            "Barres colorées : rendement spécifique réel (kWh/kWc) avec l'écart vs prévisionnel. "
            "Barres grises : objectif attendu au prorata des jours réellement en service en 2026."
        )

    with g3:
        st.subheader("Répartition mensuelle par site")
        mensuel = (
            dfy.assign(mois=dfy["date"].dt.month)
            .groupby(["mois", "site"], as_index=False)["kwh_produits"]
            .sum()
        )
        mensuel["MWh"] = mensuel["kwh_produits"] / 1000
        mensuel["Mois"] = mensuel["mois"].map(lambda m: MOIS[m - 1])
        fig3 = px.bar(
            mensuel,
            x="Mois",
            y="MWh",
            color="site",
            barmode="stack",
            category_orders={"Mois": MOIS},
            color_discrete_map=COULEURS,
            labels={"site": "Site"},
        )
        fig3.update_layout(margin=dict(t=30, b=10), legend=dict(orientation="h", y=-0.25, title=None))
        st.plotly_chart(fig3, width="stretch")
else:
    cfg_site = SITE_CFG_PAR_NOM.get(site_choisi, {})
    kwc_s = float(cfg_site.get("kwc", dfy["kwc"].iloc[0]))
    tarif_s = TARIFS.get(site_choisi, 95.0)
    cat_s = cfg_site.get("categorie", "Ombrière")

    f1, f2, f3, f4 = st.columns(4)
    f1.metric("Type d'installation", cat_s)
    f2.metric("Puissance installée", f"{fmt(kwc_s, 1)} kWc")
    f3.metric("Objectif annuel", f"{fmt(objectif_annuel_mwh, 1)} MWh")
    f4.metric("Tarif de valorisation", f"{fmt(tarif_s, 1)} €/MWh")

    col_tj, col_mj = st.columns([3, 1])
    with col_tj:
        st.subheader(f"Production journalière — {site_choisi}")
    with col_mj:
        superposer_meteo_jour = st.toggle("☀️ Ensoleillement (60 j)", value=True)

    df_jour_site = dfy.sort_values("date").copy()
    df_meteo_j_site = pd.DataFrame()
    if superposer_meteo_jour and meteo and not meteo["daily"].empty:
        df_meteo_j_site = meteo["daily"][
            (meteo["daily"]["date"] >= df_jour_site["date"].min())
            & (meteo["daily"]["date"] <= df_jour_site["date"].max())
        ].copy()

    fig_jour = make_subplots(specs=[[{"secondary_y": True}]])
    fig_jour.add_trace(
        go.Bar(
            x=df_jour_site["date"],
            y=df_jour_site["kwh_produits"],
            name="Production (kWh)",
            marker_color=COULEURS.get(site_choisi, "#10B981"),
            hovertemplate="%{x|%d/%m/%Y} : %{y:.0f} kWh<extra></extra>",
        ),
        secondary_y=False,
    )
    if not df_meteo_j_site.empty:
        fig_jour.add_trace(
            go.Scatter(
                x=df_meteo_j_site["date"],
                y=df_meteo_j_site["irrad_kwh_m2"],
                name="☀️ Irradiation solaire (kWh/m²)",
                mode="lines",
                line=dict(color="#FACC15", width=2),
                customdata=df_meteo_j_site[["meteo_label", "soleil_h"]],
                hovertemplate=(
                    "☀️ Irradiation : %{y:.2f} kWh/m² "
                    "(%{customdata[0]}, %{customdata[1]:.1f} h soleil)<extra></extra>"
                ),
            ),
            secondary_y=True,
        )

    fig_jour.update_yaxes(title_text="Production (kWh)", secondary_y=False, rangemode="tozero")
    if not df_meteo_j_site.empty:
        fig_jour.update_yaxes(
            title_text="Irradiation (kWh/m²)",
            secondary_y=True,
            rangemode="tozero",
            showgrid=False,
        )
    fig_jour.update_layout(
        margin=dict(t=20, b=10),
        legend=dict(orientation="h", y=-0.22, title=None),
        hovermode="x unified",
    )
    st.plotly_chart(fig_jour, width="stretch")

st.divider()

# ---------------------------------------------------------------- 4. Production totale depuis début d'année
if site_choisi == "Tous les sites":
    st.subheader("📈 Production totale par site depuis le début de l'année")
    df_ytd = dfy.groupby("site", as_index=False)["kwh_produits"].sum().sort_values("kwh_produits", ascending=False)
    df_ytd["MWh_label"] = df_ytd["kwh_produits"].apply(lambda x: f"{fmt(x / 1000, 1)} MWh")
    fig_ytd = px.bar(
        df_ytd,
        x="site",
        y="kwh_produits",
        color="site",
        text="MWh_label",
        color_discrete_map=COULEURS,
        labels={"kwh_produits": "Production totale (kWh)", "site": ""},
    )
    fig_ytd.update_traces(texttemplate="%{text}", textposition="outside")
    fig_ytd.update_layout(showlegend=False, margin=dict(t=30, b=10))
    st.plotly_chart(fig_ytd, width="stretch")
    st.divider()

# ---------------------------------------------------------------- 5. Rémunération mensuelle et cumulée
st.subheader("💶 Rémunération mensuelle et totale depuis le début de l'année")
df_rem = dfy.copy()
df_rem["mois_idx"] = df_rem["date"].dt.month
df_rem_mensuel = df_rem.groupby(["mois_idx", "site"], as_index=False)["kwh_produits"].sum()
df_rem_mensuel["MWh"] = df_rem_mensuel["kwh_produits"] / 1000
df_rem_mensuel["Tarif (€/MWh)"] = df_rem_mensuel["site"].map(lambda s: TARIFS.get(s, 95.0))
df_rem_mensuel["Revenus (€)"] = df_rem_mensuel["MWh"] * df_rem_mensuel["Tarif (€/MWh)"]
df_rem_mensuel["Mois"] = df_rem_mensuel["mois_idx"].apply(lambda x: MOIS[x - 1])
df_rem_mensuel["label_visuel"] = df_rem_mensuel["Revenus (€)"].apply(lambda x: f"{x:,.0f} €".replace(",", " "))

fig_rem_mensuel = px.bar(
    df_rem_mensuel,
    x="Mois",
    y="Revenus (€)",
    color="site",
    text="label_visuel",
    category_orders={"Mois": MOIS, "site": ordre_sites},
    color_discrete_map=COULEURS,
    labels={"Revenus (€)": "Revenus générés (€)", "Mois": "", "site": "Site"},
)
fig_rem_mensuel.update_traces(
    texttemplate="<b>%{text}</b>",
    textposition="inside",
    insidetextanchor="middle",
    textfont_color="white",
)
afficher_legende = site_choisi == "Tous les sites"
fig_rem_mensuel.update_layout(showlegend=afficher_legende, margin=dict(t=30, b=10))
st.plotly_chart(fig_rem_mensuel, width="stretch")

total_revenus = df_rem_mensuel["Revenus (€)"].sum()
titre_total_rev = "💰 Total généré depuis le début de l'année"
if site_choisi != "Tous les sites":
    titre_total_rev += f" - {site_choisi}"

st.metric(label=titre_total_rev, value=f"{total_revenus:,.0f} €".replace(",", " "))

if site_choisi == "Tous les sites":
    cat_par_nom = {s["nom"]: s.get("categorie", "Ombrière") for s in SITES_REF.values()}
    df_rem_mensuel["Categorie"] = df_rem_mensuel["site"].map(lambda s: cat_par_nom.get(s, "Ombrière"))

    rev_ombrieres = df_rem_mensuel.loc[df_rem_mensuel["Categorie"] == "Ombrière", "Revenus (€)"].sum()
    rev_toitures = df_rem_mensuel.loc[df_rem_mensuel["Categorie"] == "Toiture", "Revenus (€)"].sum()

    part_omb = (rev_ombrieres / total_revenus * 100) if total_revenus > 0 else 0
    part_toi = (rev_toitures / total_revenus * 100) if total_revenus > 0 else 0

    col_omb, col_toi = st.columns(2)
    col_omb.metric(
        label="⚡ Ombrières",
        value=f"{rev_ombrieres:,.0f} €".replace(",", " "),
        delta=f"{fmt(part_omb, 1)} % du total",
        delta_color="off",
    )
    col_toi.metric(
        label="🏢 Toitures",
        value=f"{rev_toitures:,.0f} €".replace(",", " "),
        delta=f"{fmt(part_toi, 1)} % du total",
        delta_color="off",
    )

st.divider()

# ---------------------------------------------------------------- 6. Comparaison Réel vs Prévisionnel (Global & par site)
titre_comp = "🎯 Production réelle vs prévisionnelle"
if site_choisi != "Tous les sites":
    titre_comp += f" — {site_choisi}"
st.subheader(titre_comp)

if objectif_annuel_mwh <= 0:
    st.info("Aucun objectif prévisionnel annuel renseigné pour ce périmètre.")
else:
    def _fmt_ecart_pct(val: float) -> str:
        val = 0.0 if abs(val) < 0.05 else val
        signe = "+" if val > 0 else ""
        return f"{signe}{fmt(val, 1)} %"

    def _fmt_ecart_mwh(val: float) -> str:
        val = 0.0 if abs(val) < 0.05 else val
        signe = "+" if val > 0 else ""
        return f"{signe}{fmt(val, 1)} MWh"

    reel_par_mois = (
        dfy.assign(mois_idx=dfy["date"].dt.month)
        .groupby("mois_idx")["kwh_produits"]
        .sum()
        .div(1000)
        .to_dict()
    )

    mois_debut_reel = int(dfy["date"].dt.month.min())
    mois_max_reel = int(dernier_jour.month)

    lignes_comp = []
    cumul_prev = 0.0
    cumul_reel = 0.0

    for idx in range(1, 13):
        prev_m = objectif_annuel_mwh * REPARTITION_MENSUELLE[idx - 1]
        reel_m = reel_par_mois.get(idx, 0.0)
        ecart_m_mwh = reel_m - prev_m
        ecart_m_pct = (ecart_m_mwh / prev_m * 100) if prev_m > 0 else 0.0

        cumul_prev += prev_m
        if idx <= mois_max_reel:
            cumul_reel += reel_m
            cumul_reel_val = cumul_reel
            ecart_c_mwh = cumul_reel - cumul_prev
            ecart_c_pct = (ecart_c_mwh / cumul_prev * 100) if cumul_prev > 0 else 0.0
        else:
            cumul_reel_val = None
            ecart_c_mwh = None
            ecart_c_pct = None

        lignes_comp.append({
            "mois_idx": idx,
            "Mois": MOIS[idx - 1],
            "Prévisionnel (MWh)": round(prev_m, 1),
            "Réel (MWh)": round(reel_m, 1),
            "Écart mois (MWh)": round(ecart_m_mwh, 1) if idx <= mois_max_reel else None,
            "Écart mois (%)": round(ecart_m_pct, 1) if idx <= mois_max_reel else None,
            "Cumul Prévisionnel (MWh)": round(cumul_prev, 1),
            "Cumul Réel (MWh)": round(cumul_reel_val, 1) if cumul_reel_val is not None else None,
            "Écart cumulé (%)": round(ecart_c_pct, 1) if ecart_c_pct is not None else None,
        })

    df_comp = pd.DataFrame(lignes_comp)

    col_comp_mens, col_comp_cumul = st.columns(2)

    with col_comp_mens:
        st.markdown("**📊 Production mensuelle (MWh)**")
        fig_comp_m = go.Figure()
        fig_comp_m.add_trace(go.Bar(
            x=df_comp["Mois"],
            y=df_comp["Prévisionnel (MWh)"],
            name="Prévisionnel",
            marker_color="rgba(148, 163, 184, 0.55)",
            text=df_comp["Prévisionnel (MWh)"].apply(lambda x: fmt(x, 1)),
            textposition="outside",
        ))
        fig_comp_m.add_trace(go.Bar(
            x=df_comp["Mois"],
            y=df_comp["Réel (MWh)"],
            name="Réel",
            marker_color="#10B981",
            text=df_comp["Réel (MWh)"].apply(lambda x: fmt(x, 1) if x > 0 else ""),
            textposition="outside",
        ))
        fig_comp_m.update_layout(
            barmode="group",
            margin=dict(t=25, b=10),
            legend=dict(orientation="h", y=-0.2, title=None),
            yaxis_title="Production (MWh)",
            hovermode="x unified",
        )
        st.plotly_chart(fig_comp_m, width="stretch")

    with col_comp_cumul:
        st.markdown("**📈 Trajectoire cumulée sur l'année (MWh)**")
        fig_comp_c = go.Figure()
        fig_comp_c.add_trace(go.Scatter(
            x=df_comp["Mois"],
            y=df_comp["Cumul Prévisionnel (MWh)"],
            name="Cumul prévisionnel",
            mode="lines+markers",
            line=dict(color="#94A3B8", width=2.5, dash="dash"),
            marker=dict(size=6),
        ))
        fig_comp_c.add_trace(go.Scatter(
            x=df_comp["Mois"],
            y=df_comp["Cumul Réel (MWh)"],
            name="Cumul réel",
            mode="lines+markers",
            line=dict(color="#10B981", width=3),
            marker=dict(size=7),
            fill="tozeroy",
            fillcolor="rgba(16, 185, 129, 0.12)",
        ))
        fig_comp_c.update_layout(
            margin=dict(t=25, b=10),
            legend=dict(orientation="h", y=-0.2, title=None),
            yaxis_title="Production cumulée (MWh)",
            hovermode="x unified",
        )
        st.plotly_chart(fig_comp_c, width="stretch")

    col_ecart_m, col_ecart_c = st.columns(2)

    with col_ecart_m:
        ligne_mois_cur = df_comp.loc[df_comp["mois_idx"] == mois_max_reel].iloc[0]
        ecart_m_cur_pct = float(ligne_mois_cur["Écart mois (%)"])
        ecart_m_cur_mwh = float(ligne_mois_cur["Écart mois (MWh)"])

        st.metric(
            label=f"Écart du mois ({MOIS[mois_max_reel - 1]} — en cours)",
            value=_fmt_ecart_pct(ecart_m_cur_pct),
            delta=f"{_fmt_ecart_mwh(ecart_m_cur_mwh)} ({fmt(ligne_mois_cur['Réel (MWh)'], 1)} vs {fmt(ligne_mois_cur['Prévisionnel (MWh)'], 1)} MWh prévus)",
        )

        df_actifs_m = df_comp[(df_comp["mois_idx"] <= mois_max_reel) & (df_comp["Réel (MWh)"] > 0)].copy()
        if not df_actifs_m.empty:
            couleurs_ecart = ["#10B981" if v >= 0 else "#EF4444" for v in df_actifs_m["Écart mois (%)"]]
            fig_ecart_m = go.Figure(go.Bar(
                x=df_actifs_m["Mois"],
                y=df_actifs_m["Écart mois (%)"],
                marker_color=couleurs_ecart,
                text=df_actifs_m["Écart mois (%)"].apply(_fmt_ecart_pct),
                textposition="outside",
            ))
            fig_ecart_m.add_hline(y=0, line_color="#94A3B8", line_width=1)
            fig_ecart_m.update_layout(
                height=230,
                margin=dict(t=25, b=10),
                yaxis_title="Écart vs prévu (%)",
                showlegend=False,
            )
            st.plotly_chart(fig_ecart_m, width="stretch")

    with col_ecart_c:
        ligne_cumul_cur = df_comp.loc[df_comp["mois_idx"] == mois_max_reel].iloc[0]
        cumul_r_cur = float(ligne_cumul_cur["Cumul Réel (MWh)"])
        cumul_p_cur = float(ligne_cumul_cur["Cumul Prévisionnel (MWh)"])
        ecart_c_cur_pct = float(ligne_cumul_cur["Écart cumulé (%)"])
        ecart_c_cur_mwh = cumul_r_cur - cumul_p_cur

        st.metric(
            label=f"Écart cumulé depuis janvier (fin {MOIS[mois_max_reel - 1]})",
            value=_fmt_ecart_pct(ecart_c_cur_pct),
            delta=f"{_fmt_ecart_mwh(ecart_c_cur_mwh)} ({fmt(cumul_r_cur, 1)} vs {fmt(cumul_p_cur, 1)} MWh prévus)",
        )

        if mois_debut_reel > 1:
            prev_depuis_mes = sum(
                objectif_annuel_mwh * REPARTITION_MENSUELLE[i - 1]
                for i in range(mois_debut_reel, mois_max_reel + 1)
            )
            ecart_mes_mwh = cumul_r_cur - prev_depuis_mes
            ecart_mes_pct = (ecart_mes_mwh / prev_depuis_mes * 100) if prev_depuis_mes > 0 else 0.0

            st.metric(
                label=f"Écart depuis mise en service ({MOIS[mois_debut_reel - 1]} → {MOIS[mois_max_reel - 1]})",
                value=_fmt_ecart_pct(ecart_mes_pct),
                delta=f"{_fmt_ecart_mwh(ecart_mes_mwh)} ({fmt(cumul_r_cur, 1)} vs {fmt(prev_depuis_mes, 1)} MWh prévus sur la période)",
            )

    with st.expander("Détail chiffré mois par mois (Prévisionnel vs Réel & Écarts %)"):
        df_aff = df_comp[[
            "Mois",
            "Prévisionnel (MWh)",
            "Réel (MWh)",
            "Écart mois (MWh)",
            "Écart mois (%)",
            "Cumul Prévisionnel (MWh)",
            "Cumul Réel (MWh)",
            "Écart cumulé (%)",
        ]].copy()
        st.dataframe(df_aff, width="stretch", hide_index=True)

    if site_choisi == "Tous les sites":
        st.caption(
            f"Objectif annuel cumulé : {fmt(objectif_annuel_mwh, 0)} MWh/an ({len(sites_actifs)} sites actifs), "
            "réparti mois par mois selon la saisonnalité solaire (de 1 % en déc. à 15 % en juil.)."
        )
    else:
        st.caption(
            f"Objectif annuel de {site_choisi} : {fmt(objectif_annuel_mwh, 1)} MWh/an, "
            "réparti mois par mois selon la saisonnalité solaire (de 1 % en déc. à 15 % en juil.)."
        )

st.divider()

# ---------------------------------------------------------------- 7. Tableau des données
with st.expander("Données journalières récentes"):
    recent = dfy.sort_values(["date", "site"], ascending=[False, True])
    st.dataframe(
        recent[["date", "site", "kwh_produits", "ratio_kwh_kwc", "source"]].head(120),
        width="stretch",
        hide_index=True,
    )
