"""Tableau de bord Streamlit : suivi des installations photovoltaïques Mauges Énergies."""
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
import requests
import streamlit as st

from config import (
    DB_PATH,
    OBJECTIF_ANNUEL_KWH,
    PUISSANCE_ANNONCEE_KWC,
    SITES_REF,
    SMA_LIVE_PATH,
    TOTAL_KWC,
    match_site,
)

TZ = ZoneInfo("Europe/Paris")
MOIS = ["Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin", "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
RELEVES_MANUELS_PATH = DB_PATH.parent / "releves_manuels.csv"
SE_LIVE_PATH = DB_PATH.parent / "solaredge_live.json"
LOGO_PATH = Path(__file__).resolve().parent / "logo_mauges.png"

COULEURS = dict(zip([s["nom"] for s in SITES_REF.values()], px.colors.qualitative.Set2))
SITE_CFG_PAR_NOM = {s["nom"]: s for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE = {s["nom"]: float(s.get("objectif_mwh", 0)) for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE["Déchèterie St Germain (SEV)"] = 22.5
TARIFS = {s["nom"]: float(s.get("tarif_eur_mwh", 95.0)) for s in SITES_REF.values()}
TARIFS["Déchèterie St Germain (SEV)"] = 95.0

st.set_page_config(page_title="Suivi Installations PV · Mauges Énergies", page_icon="⚡", layout="wide")


def fmt(x, nd=0):
    return f"{x:,.{nd}f}".replace(",", "\u00a0").replace(".", ",")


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
    )
    g["kwh_kwc"] = g["kwh"] / g["kwc"]
    g["kwh_kwc_j"] = g["kwh_kwc"] / g["jours"]
    return g


# =====================================================================
# FONCTIONS DE RÉCUPÉRATION EN DIRECT (FUSIONSOLAR MULTI-COMPTES & SMA)
# =====================================================================
FS_USER = st.secrets.get("FUSIONSOLAR_USER", os.getenv("FUSIONSOLAR_USER"))
FS_PASS = st.secrets.get("FUSIONSOLAR_PASSWORD", os.getenv("FUSIONSOLAR_PASSWORD"))
FS_USER_2 = st.secrets.get("FUSIONSOLAR_USER_2", os.getenv("FUSIONSOLAR_USER_2"))
FS_PASS_2 = st.secrets.get("FUSIONSOLAR_PASSWORD_2", os.getenv("FUSIONSOLAR_PASSWORD_2"))
FS_URL = "https://eu5.fusionsolar.huawei.com"


@st.cache_data(ttl=600)
def get_courbe_horaire(target_date: date):
    """Interroge les comptes API FusionSolar configurés pour récupérer la puissance heure par heure."""
    comptes = [(u, p) for u, p in [(FS_USER, FS_PASS), (FS_USER_2, FS_PASS_2)] if u and p]
    if not comptes:
        return pd.DataFrame(), "Identifiants FusionSolar introuvables dans les secrets Streamlit."

    lignes = []
    derniere_erreur = None
    ts = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=TZ)
    collect_time_ms = int(ts.timestamp() * 1000)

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
                derniere_erreur = f"Connexion refusée par Huawei ({fs_u})."
                continue

            auth_headers = {**headers, "X-SRX-TOKEN": token, "xsrf-token": token}
            dev_resp = session.post(
                f"{FS_URL}/thirdData/getStationList",
                headers=auth_headers,
                json={},
                timeout=15,
            )
            stations = dev_resp.json().get("data", [])
            stations_map = {}
            for s in stations:
                code = s.get("plantCode") or s.get("stationCode")
                nom = s.get("plantName") or s.get("stationName") or ""
                key = match_site(nom)
                if key and code:
                    stations_map[code] = SITES_REF[key]["nom"]

            if not stations_map:
                continue

            kpi_resp = session.post(
                f"{FS_URL}/thirdData/getKpiStationHour",
                headers=auth_headers,
                json={"stationCodes": ",".join(stations_map.keys()), "collectTime": collect_time_ms},
                timeout=15,
            )
            for item in kpi_resp.json().get("data", []):
                code = item.get("stationCode") or item.get("plantCode")
                site_nom = stations_map.get(code, code)
                data_map = item.get("dataItemMap", {})
                collect_dt = datetime.fromtimestamp(item.get("collectTime", 0) / 1000, tz=TZ)
                puissance = data_map.get("inverter_power") or data_map.get("active_power") or 0.0
                lignes.append({
                    "site": site_nom,
                    "heure": collect_dt.strftime("%H:%M"),
                    "puissance_kw": float(puissance),
                })
        except Exception as e:
            derniere_erreur = f"Erreur de communication : {e}"

    if lignes:
        return pd.DataFrame(lignes), None
    return pd.DataFrame(), derniere_erreur or "Aucune mesure horaire retournée par Huawei pour cette journée."


@st.cache_data(ttl=300)
def get_alarmes_actives():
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
                            "site": nom_site,
                            "equipement": eq.get("nom"),
                            "code": eq.get("etat"),
                        })
        except Exception:
            pass
    return alarmes


def declencher_collecte_github():
    """Envoie un ordre workflow_dispatch à GitHub Actions pour lancer la collecte."""
    gh_token = st.secrets.get("GITHUB_TOKEN", os.getenv("GITHUB_TOKEN"))
    gh_repo = st.secrets.get("GITHUB_REPO", os.getenv("GITHUB_REPO", "Nicolascartigny/ombrieres-pv-dashboard"))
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
kwc_parc = sum(float(s.get("kwc", 0)) for s in SITES_REF.values()) or PUISSANCE_ANNONCEE_KWC

st.title("⚡ Suivi & performance des installations photovoltaïques")
st.caption(
    f"Mauges Énergies · {len(SITES_REF)} sites ({nb_ombrieres} ombrières + {nb_toitures} toitures) · {fmt(kwc_parc, 1)} kWc"
)

df = load_data()
if df.empty:
    st.warning("Aucune donnée. Lancez d'abord python collect_data.py (mode démonstration sans identifiants).")
    st.stop()

df = df[df["site_key"].isin(SITES_REF)].copy()
df["site"] = df["site_key"].map(lambda k: SITES_REF[k]["nom"])
df["kwc"] = df["site_key"].map(lambda k: float(SITES_REF[k]["kwc"]))

# --- BARRE LATÉRALE ---
with st.sidebar:
    if LOGO_PATH.exists():
        st.image(str(LOGO_PATH), width="stretch")

    annees = sorted(df["date"].dt.year.unique(), reverse=True)
    annee = st.selectbox("Année", annees)

    st.divider()
    st.subheader("📍 Périmètre géographique")

    sites_tries = sorted(SITES_REF.values(), key=lambda s: s["nom"])
    options_perimetre = ["Tous les sites"] + [s["nom"] for s in sites_tries]

    def _label_perimetre(opt: str) -> str:
        if opt == "Tous les sites":
            return "🌐 Vue globale (Tous les sites)"
        cat = SITE_CFG_PAR_NOM.get(opt, {}).get("categorie", "Ombrière")
        icone = "🏢" if cat == "Toiture" else "⚡"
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
if site_choisi != "Tous les sites":
    df = df[df["site"] == site_choisi]

dfy = df[df["date"].dt.year == annee]

if dfy.empty:
    cfg_vide = SITE_CFG_PAR_NOM.get(site_choisi, {})
    fab = cfg_vide.get("fabricant", "").upper()
    if cfg_vide and not cfg_vide.get("api_active", True):
        st.info(
            f"🔌 **{site_choisi}** — Installation **en service** (supervision **{fab}**).\n\n"
            f"La remontée automatique est en attente des clés API {fab}."
        )
    else:
        st.info(f"Aucune donnée enregistrée en base pour **{site_choisi}** sur l'année **{annee}**.")
    st.stop()

sites_actifs = dfy["site"].unique()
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

# ---------------------------------------------------------------- KPI & MAINTENANCE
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

# Rémunération du mois en cours et delta vs mois précédent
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

alarmes = get_alarmes_actives()
if alarmes:
    details = ", ".join(f"{a['site']} ({a['equipement']})" for a in alarmes)
    st.error(f"🚨 **Attention :** {len(alarmes)} alerte(s) technique(s) active(s) : {details}")
else:
    st.success("✅ **État du parc :** Tous les onduleurs et centrales fonctionnent normalement (aucun défaut actif).")

sites_attente = [
    s["nom"] for s in SITES_REF.values()
    if not s.get("api_active", True) and s["nom"] not in sites_actifs
]
if sites_attente and site_choisi == "Tous les sites":
    st.info(f"ℹ️ Installations en service en attente de raccordement API : {', '.join(sites_attente)}")

st.divider()

# ---------------------------------------------------------------- 1. Graphique en Direct
st.subheader("⚡ Puissance en direct (Aujourd'hui)")
with st.spinner("Récupération des données en temps réel..."):
    df_direct, direct_err = get_courbe_horaire(date.today())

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
                        "heure": pt["heure"],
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
                        "heure": pt["heure"],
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
