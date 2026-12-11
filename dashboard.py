"""Tableau de bord Streamlit : suivi des installations photovoltaïques Mauges Énergies."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, date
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
MOIS = ["Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
        "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc."]
COULEURS = dict(zip([s["nom"] for s in SITES_REF.values()], px.colors.qualitative.Set2))

# Référentiels construits dynamiquement depuis config.py
SITE_CFG_PAR_NOM = {s["nom"]: s for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE = {s["nom"]: s.get("objectif_mwh", 0) for s in SITES_REF.values()}
OBJECTIFS_PAR_SITE["Déchèterie St Germain"] = 22.5

TARIFS = {s["nom"]: s.get("tarif_eur_mwh", 95.0) for s in SITES_REF.values()}
TARIFS["Déchèterie St Germain"] = 95.0

st.set_page_config(page_title="Suivi Installations PV", page_icon="⚡", layout="wide")


def fmt(x, nd=0):
    return f"{x:,.{nd}f}".replace(",", "\u00a0").replace(".", ",")


RELEVES_MANUELS_PATH = DB_PATH.parent / "releves_manuels.csv"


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
    g = d.groupby("site", as_index=False).agg(kwh=("kwh_produits", "sum"), kwc=("kwc", "first"),
                                              jours=("date", "nunique"))
    g["kwh_kwc"] = g["kwh"] / g["kwc"]
    g["kwh_kwc_j"] = g["kwh_kwc"] / g["jours"]
    return g


# =====================================================================
# FONCTIONS DE RÉCUPÉRATION EN DIRECT (FUSIONSOLAR + SMA)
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
    """Vérifie les alertes/défauts actifs sur les centrales (SMA ennexOS)."""
    alarmes = []
    if SMA_LIVE_PATH.exists():
        try:
            sma_data = json.loads(SMA_LIVE_PATH.read_text(encoding="utf-8"))
            for site_info in sma_data.get("sites", {}).values():
                for eq in site_info.get("equipements", []):
                    if eq.get("etat") not in (307, None):
                        alarmes.append({
                            "site": site_info["nom"],
                            "equipement": eq.get("nom"),
                            "code": eq.get("etat"),
                        })
        except Exception:
            pass
    return alarmes
def declencher_collecte_github():
    """Envoie un ordre workflow_dispatch à GitHub Actions pour lancer la collecte SMA."""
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
            return True, "Collecte SMA lancée sur GitHub (~1 min 30 s). Recliquez ensuite pour charger la courbe mise à jour."
        return False, f"Erreur GitHub Actions ({resp.status_code}) : {resp.text[:150]}"
    except Exception as e:
        return False, f"Impossible de joindre GitHub : {e}"

# =====================================================================
# INTERFACE PRINCIPALE
# =====================================================================
nb_omb = sum(1 for s in SITES_REF.values() if s.get("categorie", "Ombrière") == "Ombrière")
nb_toi = sum(1 for s in SITES_REF.values() if s.get("categorie") == "Toiture")

st.title("⚡ Suivi & performance des installations photovoltaïques")
st.caption(f"Mauges Énergies · {len(SITES_REF)} sites ({nb_omb} ombrières + {nb_toi} toitures) · {fmt(TOTAL_KWC, 1)} kWc")

df = load_data()
if df.empty:
    st.warning("Aucune donnée. Lancez d'abord `python collect_data.py`.")
    st.stop()

df = df[df["site_key"].isin(SITES_REF)].copy()
df["site"] = df["site_key"].map(lambda k: SITES_REF[k]["nom"])
df["kwc"] = df["site_key"].map(lambda k: SITES_REF[k]["kwc"])

with st.sidebar:
    st.image("logo_mauges.png", use_container_width=True)

    st.markdown("### 🎛️ Panneau de contrôle")

    annees = sorted(df["date"].dt.year.unique(), reverse=True)
    annee = st.selectbox("📅 Année d'analyse", annees)

    st.divider()

    st.markdown("### 📍 Périmètre géographique")

    # Tous les sites configurés (ombrières + toitures) ont leur onglet dédié
    noms_sites_tous = sorted(
        set(df["site"].unique().tolist()) | {s["nom"] for s in SITES_REF.values()}
    )

    def _libelle_menu(nom_site: str) -> str:
        cat = SITE_CFG_PAR_NOM.get(nom_site, {}).get("categorie", "Ombrière")
        icone = "🏢" if cat == "Toiture" else "⚡"
        return f"{icone} {nom_site}"

    map_menu = {"🌍 Vue globale (Tous les sites)": "Tous les sites"}
    for nom_site in noms_sites_tous:
        map_menu[_libelle_menu(nom_site)] = nom_site

    choix_radio = st.radio(
        label="Sélection du site",
        options=list(map_menu.keys()),
        label_visibility="collapsed"
    )
    site_choisi = map_menu[choix_radio]

    # Encart récapitulatif lorsqu'un site précis est sélectionné
    if site_choisi != "Tous les sites" and site_choisi in SITE_CFG_PAR_NOM:
        cfg_s = SITE_CFG_PAR_NOM[site_choisi]
        tarif_mwh = cfg_s.get("tarif_eur_mwh", 95.0)
        tarif_kwh = tarif_mwh / 1000
        st.info(
            f"**{cfg_s.get('categorie', 'Ombrière')}** · **{fmt(cfg_s.get('kwc', 0), 2)} kWc**\n\n"
            f"Tarif : **{fmt(tarif_kwh, 4)} €/kWh** ({fmt(tarif_mwh, 1)} €/MWh)\n\n"
            f"Objectif : **{cfg_s.get('objectif_mwh', 0)} MWh/an**"
        )

    st.divider()

    if st.button("🔄 Rafraîchir les données API", use_container_width=True, type="primary"):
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

# --- CALCUL DE L'ORDRE DYNAMIQUE DES SITES ---
df_ytd_global = dfy.groupby("site", as_index=False)["kwh_produits"].sum().sort_values("kwh_produits", ascending=False)
ordre_sites = df_ytd_global["site"].tolist()

if (dfy["source"] == "mock").any():
    st.info("Données de démonstration (mode MOCK) : renseignez les identifiants API pour les données réelles.")

# ---------------------------------------------------------------- KPI & MAINTENANCE
dernier_jour = dfy["date"].max()

# --- 1. Calculs Jour ---
jour_df = dfy[dfy["date"] == dernier_jour]
prod_jour = jour_df["kwh_produits"].sum()

jour_prec = dernier_jour - pd.Timedelta(days=1)
prod_jour_prec = df[df["date"] == jour_prec]["kwh_produits"].sum()
delta_jour = prod_jour - prod_jour_prec if prod_jour_prec > 0 else 0

# --- 2. Calculs Mois (Month-to-Date vs même période mois précédent) ---
mois_df = dfy[dfy["date"].dt.month == dernier_jour.month]
prod_mois = mois_df["kwh_produits"].sum()

annee_prec_mois = dernier_jour.year if dernier_jour.month > 1 else dernier_jour.year - 1
mois_prec_idx = dernier_jour.month - 1 if dernier_jour.month > 1 else 12
df_mois_prec = df[(df["date"].dt.year == annee_prec_mois) &
                  (df["date"].dt.month == mois_prec_idx) &
                  (df["date"].dt.day <= dernier_jour.day)]
prod_mois_prec = df_mois_prec["kwh_produits"].sum()
delta_mois = prod_mois - prod_mois_prec if prod_mois_prec > 0 else 0

# --- 3. Calculs Année (Year-to-Date vs même période année précédente) ---
total_annee = dfy["kwh_produits"].sum()

df_annee_prec = df[(df["date"].dt.year == dernier_jour.year - 1) &
                   (df["date"].dt.dayofyear <= dernier_jour.dayofyear)]
prod_annee_prec = df_annee_prec["kwh_produits"].sum()
delta_annee = total_annee - prod_annee_prec if prod_annee_prec > 0 else 0

# --- 4. Rémunération du mois ---
def calc_rev(d):
    if d.empty:
        return 0
    g = d.groupby("site")["kwh_produits"].sum().reset_index()
    return ((g["kwh_produits"] / 1000) * g["site"].map(lambda s: TARIFS.get(s, 95.0))).sum()

rev_mois = calc_rev(mois_df)
rev_mois_prec = calc_rev(df_mois_prec)
delta_rev = rev_mois - rev_mois_prec if rev_mois_prec > 0 else 0

# --- 5. Taux de réalisation ---
taux = total_annee / OBJECTIF_ANNUEL_KWH if OBJECTIF_ANNUEL_KWH > 0 else 0

def fmt_delta(val, unit, dec=0):
    if val == 0:
        return None
    s = f"{val:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", " ")
    return f"{s} {unit}"

# === Affichage des 5 colonnes ===
k1, k2, k3, k4, k5 = st.columns(5)

k1.metric(f"Prod. du jour ({dernier_jour:%d/%m})",
          f"{fmt(prod_jour)} kWh",
          fmt_delta(delta_jour, "kWh", 0))

k2.metric(f"Prod. de {MOIS[dernier_jour.month - 1].lower()}",
          f"{fmt(prod_mois / 1000, 1)} MWh",
          fmt_delta(delta_mois / 1000, "MWh", 1))

k3.metric("Prod. de l'année",
          f"{fmt(total_annee / 1000, 1)} MWh",
          fmt_delta(delta_annee / 1000, "MWh", 1))

k4.metric(f"Rémunération ({MOIS[dernier_jour.month - 1].lower()})",
          f"{fmt(rev_mois)} €",
          fmt_delta(delta_rev, "€", 0))

k5.metric("Taux de réalisation",
          f"{fmt(taux * 100, 1)} %",
          f"{fmt(total_annee / 1000, 1)} / {fmt(OBJECTIF_ANNUEL_KWH / 1000)} MWh",
          delta_color="off")

alarmes = get_alarmes_actives()
if alarmes:
    details = ", ".join(f"{a['site']} ({a['equipement']} : code {a['code']})" for a in alarmes)
    st.error(f"🚨 **Attention :** {len(alarmes)} alerte(s) technique(s) active(s) détectée(s) — {details}")
else:
    st.success("✅ **État du parc :** Tous les onduleurs et centrales fonctionnent normalement (aucun défaut actif).")

sites_attente_api = [
    s["nom"] for s in SITES_REF.values()
    if s.get("api_active") is False and s["nom"] not in dfy["site"].unique()
]
if site_choisi == "Tous les sites" and sites_attente_api:
    st.caption(f"ℹ️ Installations en service en attente de raccordement API : {', '.join(sites_attente_api)}.")

st.divider()

# ---------------------------------------------------------------- 1. Graphique en Direct
st.subheader("⚡ Puissance en direct (Aujourd'hui)")

with st.spinner("Récupération des données en temps réel..."):
    df_direct, direct_err = get_courbe_horaire(date.today())

sma_maj = None
if SMA_LIVE_PATH.exists():
    try:
        sma_data = json.loads(SMA_LIVE_PATH.read_text(encoding="utf-8"))
        updated_at = sma_data.get("updated_at", "")
        if updated_at.startswith(date.today().isoformat()):
            sma_maj = updated_at[-8:-3]
            lignes_sma = []
            for site_info in sma_data.get("sites", {}).values():
                for pt in site_info.get("courbe_jour", []):
                    lignes_sma.append({
                        "site": site_info["nom"],
                        "heure": pt["heure"],
                        "puissance_kw": float(pt["puissance_kw"]),
                    })
            if lignes_sma:
                df_sma_dir = pd.DataFrame(lignes_sma)
                if df_direct is not None and not df_direct.empty:
                    df_direct = pd.concat([df_direct, df_sma_dir], ignore_index=True)
                else:
                    df_direct = df_sma_dir
    except Exception:
        pass

if df_direct is not None and not df_direct.empty:
    df_direct["heure_dt"] = pd.to_datetime(
        date.today().isoformat() + " " + df_direct["heure"].astype(str)
    )
    df_direct = df_direct.sort_values("heure_dt")
    if site_choisi != "Tous les sites":
        df_direct = df_direct[df_direct["site"] == site_choisi]

    if not df_direct.empty:
        fig_direct = px.line(
            df_direct,
            x="heure_dt",
            y="puissance_kw",
            color="site",
            category_orders={"site": ordre_sites},
            color_discrete_map=COULEURS,
            markers=True,
            labels={"puissance_kw": "Puissance (kW)", "heure_dt": ""}
        )
        fig_direct.update_xaxes(tickformat="%H:%M", hoverformat="%H:%M")
        fig_direct.update_traces(line=dict(width=2.5), marker=dict(size=5))
        fig_direct.update_layout(
            margin=dict(t=30, b=10),
            legend=dict(orientation="h", y=-0.25, title=None),
            hovermode="x unified"
        )
        st.plotly_chart(fig_direct, width="stretch")
        info_sma = f" · Dernier relevé SMA à {sma_maj}." if sma_maj else "."
        st.caption(f"Données FusionSolar (pas horaire, délai 1 à 2 h) et SMA ennexOS (pas 5 min){info_sma}")
    else:
        st.info(f"Le site '{site_choisi}' n'a pas encore transmis de données aujourd'hui.")
else:
    msg = direct_err or "Vérifiez vos identifiants dans les secrets Streamlit."
    st.info(f"Les données en direct sont indisponibles pour le moment. {msg}")

st.divider()

# ---------------------------------------------------------------- 2. Graphique : Production mensuelle
st.subheader("⚡ Production mensuelle et cumulée")

df_mensuel = dfy.copy()
df_mensuel["mois_idx"] = df_mensuel["date"].dt.month

prod_mensuelle = df_mensuel.groupby(["mois_idx", "site"], as_index=False)["kwh_produits"].sum()
prod_mensuelle["MWh"] = prod_mensuelle["kwh_produits"] / 1000
prod_mensuelle["Mois"] = prod_mensuelle["mois_idx"].apply(lambda x: MOIS[x - 1])
prod_mensuelle["label_visuel"] = prod_mensuelle["MWh"].apply(lambda x: f"{x:,.1f}".replace(".", ","))

fig_prod = px.bar(
    prod_mensuelle,
    x="Mois",
    y="MWh",
    color="site",
    text="label_visuel",
    category_orders={"Mois": MOIS, "site": ordre_sites},
    color_discrete_map=COULEURS,
    labels={"MWh": "Production (MWh)", "Mois": ""}
)

fig_prod.update_traces(
    texttemplate='<b>%{text}</b>',
    textposition='inside',
    insidetextanchor='middle',
    textfont_color='white'
)

afficher_legende = (site_choisi == "Tous les sites")
fig_prod.update_layout(showlegend=afficher_legende, margin=dict(t=30, b=10))
st.plotly_chart(fig_prod, width="stretch")

total_prod_mwh = dfy["kwh_produits"].sum() / 1000
total_str = f"{total_prod_mwh:,.1f} MWh".replace(",", "X").replace(".", ",").replace("X", " ")

titre_total = "⚡ Production totale cumulée"
if site_choisi != "Tous les sites":
    titre_total += f" - {site_choisi}"

st.metric(label=titre_total, value=total_str)

st.divider()

# ---------------------------------------------------------------- 4. Focus mensuel : Production & Rémunération
st.subheader("📅 Focus mensuel par site (Production & Rémunération)")

now_paris = pd.Timestamp.now(tz=TZ)
mois_prec_dt = now_paris.replace(day=1) - pd.Timedelta(days=1)

label_courant = f"Mois en cours ({MOIS[now_paris.month - 1]} {now_paris.year})"
label_prec = f"Mois précédent ({MOIS[mois_prec_dt.month - 1]} {mois_prec_dt.year})"

choix_mois = st.radio(
    "Période à afficher :",
    options=[label_courant, label_prec],
    horizontal=True,
    label_visibility="collapsed"
)

if choix_mois == label_courant:
    target_month, target_year = now_paris.month, now_paris.year
else:
    target_month, target_year = mois_prec_dt.month, mois_prec_dt.year

df_mois = df[(df["date"].dt.month == target_month) & (df["date"].dt.year == target_year)]

if df_mois.empty:
    st.info(f"Aucune donnée de production disponible pour {MOIS[target_month - 1]} {target_year}.")
else:
    df_focus = df_mois.groupby("site", as_index=False)["kwh_produits"].sum()
    df_focus["MWh"] = pd.to_numeric(df_focus["kwh_produits"], errors="coerce").fillna(0) / 1000
    df_focus["Tarif (€/MWh)"] = pd.to_numeric(
        df_focus["site"].map(lambda s: TARIFS.get(s, 95.0)), errors="coerce"
    ).fillna(0)
    df_focus["Revenus (€)"] = df_focus["MWh"] * df_focus["Tarif (€/MWh)"]

    df_focus["label_prod"] = df_focus["MWh"].apply(lambda x: f"{x:,.1f} MWh".replace(",", " ").replace(".", ","))
    df_focus["label_rev"] = df_focus["Revenus (€)"].apply(lambda x: f"{x:,.0f} €".replace(",", " "))

    col_prod, col_rev = st.columns(2)

    with col_prod:
        st.markdown(f"**⚡ Production ({MOIS[target_month - 1]} {target_year})**")
        fig_prod_mois = px.bar(
            df_focus,
            x="site",
            y="MWh",
            color="site",
            text="label_prod",
            category_orders={"site": ordre_sites},
            color_discrete_map=COULEURS,
            labels={"MWh": "Production (MWh)", "site": ""}
        )
        fig_prod_mois.update_traces(
            texttemplate='<b>%{text}</b>',
            textposition='inside',
            insidetextanchor='middle',
            textfont_color='white'
        )
        fig_prod_mois.update_layout(showlegend=False, margin=dict(t=20, b=10))
        st.plotly_chart(fig_prod_mois, width="stretch")

    with col_rev:
        st.markdown(f"**💶 Rémunération ({MOIS[target_month - 1]} {target_year})**")
        fig_rem_mois = px.bar(
            df_focus,
            x="site",
            y="Revenus (€)",
            color="site",
            text="label_rev",
            category_orders={"site": ordre_sites},
            color_discrete_map=COULEURS,
            labels={"Revenus (€)": "Revenus (€)", "site": ""}
        )
        fig_rem_mois.update_traces(
            texttemplate='<b>%{text}</b>',
            textposition='inside',
            insidetextanchor='middle',
            textfont_color='white'
        )
        fig_rem_mois.update_layout(showlegend=False, margin=dict(t=20, b=10))
        st.plotly_chart(fig_rem_mois, width="stretch")

st.divider()

# ---------------------------------------------------------------- 5. Graphique : Rémunération mensuelle et cumulée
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
    labels={"Revenus (€)": "Revenus générés (€)", "Mois": ""}
)

fig_rem_mensuel.update_traces(
    texttemplate='<b>%{text}</b>',
    textposition='inside',
    insidetextanchor='middle',
    textfont_color='white'
)

afficher_legende = (site_choisi == "Tous les sites")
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
    REPARTITION_MENSUELLE = [0.02, 0.05, 0.09, 0.11, 0.13, 0.14, 0.15, 0.13, 0.10, 0.05, 0.02, 0.01]

    reel_par_mois = (
        dfy.assign(mois_idx=dfy["date"].dt.month)
        .groupby("mois_idx")["kwh_produits"]
        .sum()
        .div(1000)
        .to_dict()
    )

    mois_max_reel = int(dernier_jour.month)
    lignes_comp = []
    cumul_prev = 0.0
    cumul_reel = 0.0

    for idx in range(1, 13):
        prev_m = objectif_annuel_mwh * REPARTITION_MENSUELLE[idx - 1]
        reel_m = reel_par_mois.get(idx, 0.0)
        cumul_prev += prev_m
        if idx <= mois_max_reel:
            cumul_reel += reel_m
            cumul_reel_val = cumul_reel
        else:
            cumul_reel_val = None

        lignes_comp.append({
            "Mois": MOIS[idx - 1],
            "Prévisionnel (MWh)": round(prev_m, 1),
            "Réel (MWh)": round(reel_m, 1),
            "Cumul Prévisionnel (MWh)": round(cumul_prev, 1),
            "Cumul Réel (MWh)": round(cumul_reel_val, 1) if cumul_reel_val is not None else None,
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

    if site_choisi == "Tous les sites":
        st.caption(
            f"Base prévisionnelle : {fmt(objectif_annuel_mwh, 0)} MWh/an pour les {len(sites_actifs)} sites actifs, "
            "ventilée selon la courbe d'ensoleillement mensuelle."
        )
    else:
        st.caption(
            f"Base prévisionnelle pour {site_choisi} : {fmt(objectif_annuel_mwh, 1)} MWh/an, "
            "ventilée selon la courbe d'ensoleillement mensuelle."
        )

st.divider()

# ---------------------------------------------------------------- Tableau des données
with st.expander("Données journalières récentes"):
    recent = dfy.sort_values(["date", "site"], ascending=[False, True])
    st.dataframe(recent[["date", "site", "kwh_produits", "ratio_kwh_kwc", "source"]].head(120),
                 width="stretch", hide_index=True)
