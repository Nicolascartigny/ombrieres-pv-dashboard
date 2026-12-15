import ast
import calendar
import os
import py_compile
import pandas as pd
import plotly.graph_objects as go

# Test rapide du calcul prorata sur un jeu de données représentatif
REPARTITION_MENSUELLE = [0.02, 0.05, 0.09, 0.11, 0.13, 0.14, 0.15, 0.13, 0.10, 0.05, 0.02, 0.01]

def calc_attendu_prorata_kwh_kwc(annee: int, d_debut: pd.Timestamp, d_fin: pd.Timestamp, objectif_mwh: float, kwc: float) -> float:
    if objectif_mwh <= 0 or kwc <= 0:
        return 0.0
    poids_actif = 0.0
    for m in range(d_debut.month, d_fin.month + 1):
        nb_jours_mois = calendar.monthrange(annee, m)[1]
        j_deb = d_debut.day if m == d_debut.month else 1
        j_fin = d_fin.day if m == d_fin.month else nb_jours_mois
        jours_actifs = max(0, j_fin - j_deb + 1)
        poids_actif += REPARTITION_MENSUELLE[m - 1] * (jours_actifs / nb_jours_mois)
    return (objectif_mwh * 1000.0 / kwc) * poids_actif

print("Test CTT (janv -> 14 déc):", round(calc_attendu_prorata_kwh_kwc(2026, pd.Timestamp("2026-01-01"), pd.Timestamp("2026-12-14"), 95.0, 90.2)))
print("Test Complexe Sportif (4 sept -> 14 déc):", round(calc_attendu_prorata_kwh_kwc(2026, pd.Timestamp("2026-09-04"), pd.Timestamp("2026-12-14"), 105.0, 97.0)))

# Génération du fichier dashboard.py complet et vérifié
for f in os.listdir("."):
    if f.startswith("dashboard") and f.endswith(".py"):
        os.remove(f)

code = '''"""Tableau de bord Streamlit : suivi des installations photovoltaïques Mauges Énergies."""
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
import requests
import streamlit as st

from config import DB_PATH, OBJECTIF_ANNUEL_KWH, PUISSANCE_ANNONCEE_KWC, SITES_REF, SMA_LIVE_PATH, TOTAL_KWC, match_site

TZ = ZoneInfo("Europe/Paris")
MOIS = ["Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin", "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
REPARTITION_MENSUELLE = [0.02, 0.05, 0.09, 0.11, 0.13, 0.14, 0.15, 0.13, 0.10, 0.05, 0.02, 0.01]
RELEVES_MANUELS_PATH = DB_PATH.parent / "releves_manuels.csv"
SE_LIVE_PATH = DB_PATH.parent / "solaredge_live.json"
LOGO_PATH = Path(__file__).resolve().parent / "logo_mauges.png"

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
    return f"{x:,.{nd}f}".replace(",", "\\u00a0").replace(".", ",")


def _get_secret(key: str, default=None):
    try:
        if key in st.secrets:
            return st.secrets[key]
    except Exception:
        pass
    return os.getenv(key, default)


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
else:
    cfg_vide = SITE_CFG_PAR_NOM.get(site_choisi, {})
    fab = cfg_vide.get("fabricant", "").upper()
    if cfg_vide and not cfg_vide.get("api_active", True):
        st.info(
            f"🔌 **{site_choisi}** — Installation **en service** (supervision **{fab}**).\\n\\n"
            f"La remontée automatique est en attente des clés API {fab}."
        )
        st.stop()
    elif cfg_vide:
        f1, f2, f3, f4 = st.columns(4)
        f1.metric("Type d'installation", cfg_vide.get("categorie", "Ombrière"))
        f2.metric("Puissance installée", f"{fmt(float(cfg_vide.get('kwc', 0)), 1)} kWc")
        f3.metric("Objectif annuel", f"{fmt(float(cfg_vide.get('objectif_mwh', 0)), 1)} MWh")
        f4.metric("Tarif de valorisation", f"{fmt(float(cfg_vide.get('tarif_eur_mwh', 95.0)), 1)} €/MWh")
        st.info(
            f"ℹ️ **{site_choisi}** est bien raccordée à l'API **{fab}** (courbe en direct ci-dessous). "
            "L'historique journalier sera chargé lors de la prochaine exécution de la collecte GitHub Actions."
        )
        st.divider()
    else:
        st.info(f"Aucune donnée enregistrée en base pour **{site_choisi}** sur l'année **{annee}**.")
        st.stop()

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
    # Dédoublonnage, conversion en horodatage réel et filtrage aux heures de journée
    df_direct = df_direct.groupby(["site", "heure"], as_index=False)["puissance_kw"].max()
    df_direct["heure_dt"] = pd.to_datetime(date.today().isoformat() + " " + df_direct["heure"])

    actifs_dir = df_direct[df_direct["puissance_kw"] > 0]
    if not actifs_dir.empty:
        h_debut = actifs_dir["heure_dt"].min() - pd.Timedelta(minutes=30)
        h_fin = actifs_dir["heure_dt"].max() + pd.Timedelta(minutes=30)
        df_direct = df_direct[(df_direct["heure_dt"] >= h_debut) & (df_direct["heure_dt"] <= h_fin)]
    else:
        df_direct = df_direct[(df_direct["heure"] >= "07:00") & (df_direct["heure"] <= "20:00")]

    df_direct = df_direct.sort_values(["heure_dt", "site"], ascending=[True, True])

if df_direct is not None and not df_direct.empty:
    fig_direct = px.line(
        df_direct,
        x="heure_dt",
        y="puissance_kw",
        color="site",
        color_discrete_map=COULEURS,
        markers=True,
        labels={"puissance_kw": "Puissance (kW)", "heure_dt": "", "site": "Site"},
    )
    fig_direct.update_xaxes(tickformat="%H:%M", hoverformat="%H:%M")
    fig_direct.update_traces(line=dict(width=2.5), marker=dict(size=5))
    fig_direct.update_layout(
        margin=dict(t=30, b=10),
        legend=dict(orientation="h", y=-0.25, title=None),
        hovermode="x unified",
    )
    st.plotly_chart(fig_direct, width="stretch")
    note_direct = "Données FusionSolar (pas horaire, délai 1 à 2 h) et SMA ennexOS (pas 15 min)."
    if sma_updated_label:
        note_direct += f" Dernier relevé SMA à {sma_updated_label}."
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

    st.subheader(f"Production journalière — {site_choisi}")
    fig_jour = px.bar(
        dfy.sort_values("date"),
        x="date",
        y="kwh_produits",
        color_discrete_sequence=[COULEURS.get(site_choisi, "#10B981")],
        labels={"date": "", "kwh_produits": "Production (kWh)"},
    )
    fig_jour.update_layout(margin=dict(t=20, b=10), showlegend=False)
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
'''

ast.parse(code)
with open("dashboard.py", "w", encoding="utf-8", newline="\n") as f:
    f.write(code)
py_compile.compile("dashboard.py", doraise=True)
print("OK - dashboard.py généré et compilé avec succès (", len(code.splitlines()), "lignes)")
