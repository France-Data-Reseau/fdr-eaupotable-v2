# -*- coding: utf-8 -*-
"""
Module de calcul du besoin de renouvellement des canalisations.
Projection du besoin théorique (Weibull) + rattrapage du backlog lissé.
Stocke toutes les métriques nécessaires pour Superset.
"""

import logging
from datetime import datetime

import numpy as np
import pandas as pd
import psycopg
from sqlalchemy import create_engine, text

from fdr_etl.etl.material_config import (
    DEFAULT_ESL,
    DEFAULT_SHAPE,
    DICT_MAT_FAMILY,
    TAUX_INFLATION,
)
from fdr_etl.etl.sql_queries import REPARATION_FILTER_PARAMS, get_reparation_filter

logger = logging.getLogger(__name__)


def weibull_cumulative(t, shape: float, scale: float):
    return np.where(t <= 0, 0.0, 1 - np.exp(-((t / scale) ** shape)))


def get_historic_start_year(engine, import_id_str: str) -> int:
    """Année de début de l'historique fiable des réparations."""
    query = text(f"""
        SELECT MIN(EXTRACT(YEAR FROM r."dateIntervention"::timestamp)) as min_year
        FROM aep_reparation r
        INNER JOIN aep_canalisation c
                ON r.canalisation_fid = c.fid
               AND r.file_id = c.file_id
        WHERE c.file_id = :import_id AND r."dateIntervention" IS NOT NULL
          AND {get_reparation_filter("r")}
    """)
    with engine.connect() as conn:
        result = conn.execute(
            query, {"import_id": import_id_str, **REPARATION_FILTER_PARAMS}
        ).scalar()
    if result and result > 1900:
        logger.info(f"📅 Année de début d'observation : {int(result)}")
        return int(result)
    logger.warning("⚠️ Début observation inconnu → 2000")
    return 2000


def get_pipe_data_for_renewal(engine, import_id_str: str) -> pd.DataFrame:
    """Récupère les données canalisations pour un import."""
    query = text(f"""
        SELECT
            c.id_aep_canalisation,
            c.materiau,
            c.date_pose,
            EXTRACT(YEAR FROM CURRENT_DATE) - c.date_pose as age,
            COALESCE(r.cnt, 0) as nb_casses,
            r.annee_1ere_casse - c.date_pose as age_premiere_casse,
            ST_Length(c.geom) / 1000.0 as longueur_km,
            c.diametre_num,
            COALESCE(c.dia_ens, 'Indéterminé') as dia_ens,
            COALESCE(c.ddp_ens, 'Indéterminé') as ddp_ens,
            c.file_id
        FROM aep_canalisation c
        LEFT JOIN (
            SELECT
                r.file_id,
                r.canalisation_fid,
                COUNT(*) as cnt,
                MIN(EXTRACT(YEAR FROM r."dateIntervention"::timestamp)) as annee_1ere_casse
            FROM aep_reparation r
            INNER JOIN aep_canalisation rc
                     ON r.canalisation_fid = rc.fid
                   AND r.file_id = rc.file_id
            WHERE r.file_id = :import_id
              AND r."dateIntervention" IS NOT NULL
              AND EXTRACT(YEAR FROM r."dateIntervention"::timestamp) >= rc.date_pose
              AND {get_reparation_filter("r")}
            GROUP BY r.file_id, r.canalisation_fid
        ) r ON r.canalisation_fid = c.fid
           AND r.file_id = c.file_id
        WHERE c.type_reseau = 'aep'
          AND (c.fictif IS NULL OR LOWER(TRIM(c.fictif)) NOT IN ('1', 'true', 'vrai'))
          AND c.etat_service = 'en_service'
          AND (c.diametre_num IS NULL OR c.diametre_num > 25)
          AND c.date_pose IS NOT NULL AND c.date_pose > 1700
          AND c.date_pose <= EXTRACT(YEAR FROM CURRENT_DATE)
          AND c.geom IS NOT NULL                -- géométrie invalide/absente → longueur inconnue
          AND ST_Length(c.geom) > 0
          AND c.file_id = :import_id
    """)
    df = pd.read_sql(
        query, engine, params={"import_id": import_id_str, **REPARATION_FILTER_PARAMS}
    )

    valides = np.isfinite(df["longueur_km"].to_numpy(dtype=float)) & (
        df["longueur_km"] > 0
    )
    if (~valides).any():
        logger.warning(
            f"⚠️ {int((~valides).sum())} canalisation(s) sans longueur exploitable exclue(s) du calcul."
        )
    return df.loc[valides].reset_index(drop=True)


def calculate_base_projections(df_pipes, esl_dict, shape_dict, horizon_years=120):
    """
    Calcule les projections de besoin théorique (sans rattrapage).

    Le besoin d'une année ne dépend, pour un matériau donné, que de l'âge du tronçon
    (année - date de pose). On agrège donc d'abord le linéaire et le coût de base par
    année de pose, puis on applique la loi de Weibull à ces agrégats :

        besoin[a] = Σ_tronçons L_p · P(a − pose_p) = Σ_années de pose L(y) · P(a − y)

    Le résultat est mathématiquement identique au calcul tronçon par tronçon, mais :
        - temps   : O(n + U·A) au lieu de O(n·A)
        - mémoire : O(U·A)     au lieu de O(n·A)
    avec n = nb de tronçons, U = nb d'années de pose distinctes,
    A = nb d'années projetées. La mémoire ne dépend plus de la taille du réseau.
    (réduite à quelques dizaines de Mo au lieu de plusieurs Go)

    Retourne (df_annual, backlog_km, backlog_euro).
    """
    current_year = datetime.now().year
    raw_max_esl = max(esl_dict.values(), default=100)
    max_esl = min(raw_max_esl, 200)
    start_year = max(current_year - int(max_esl * 1.5), 1900)
    years = np.arange(start_year, current_year + horizon_years + 1)
    inflation = (1 + TAUX_INFLATION) ** np.maximum(0, years - current_year)
    is_past = years < current_year

    agg_records = []
    backlog_m = 0.0
    backlog_euro = 0.0

    for materiau, df_mat in df_pipes.groupby("materiau"):
        shape = shape_dict.get(materiau, 2.0)
        scale = esl_dict.get(materiau, 70)
        if scale > 1000 or scale < 1:
            logger.warning(f"Scale invalide {materiau}: {scale} -> 70")
            scale, shape = 70.0, 2.0

        inst_years = pd.to_numeric(df_mat["date_pose"], errors="coerce").to_numpy(
            dtype=float
        )
        lengths_m = (
            pd.to_numeric(df_mat["longueur_km"], errors="coerce").to_numpy(dtype=float)
            * 1000.0
        )
        diameters = (
            pd.to_numeric(df_mat["diametre_num"], errors="coerce")
            .fillna(100)
            .to_numpy(dtype=float)
        )
        cost_per_m = 0.0004 * diameters**2 + 0.4579 * diameters + 248.6

        valid = np.isfinite(inst_years) & np.isfinite(lengths_m)
        if not valid.any():
            continue

        # Agrégation par année de pose : O(n)
        pose_years, inv = np.unique(inst_years[valid], return_inverse=True)
        length_by_pose = np.bincount(
            inv, weights=lengths_m[valid], minlength=pose_years.size
        )
        cost_by_pose = np.bincount(
            inv, weights=(lengths_m * cost_per_m)[valid], minlength=pose_years.size
        )

        # Probabilité de renouvellement par (année de pose × année projetée) : O(U·A)
        t = np.clip(years[np.newaxis, :] - pose_years[:, np.newaxis], 0, None)
        prob = weibull_cumulative(t, shape, scale) - weibull_cumulative(
            np.clip(t - 1, 0, None), shape, scale
        )

        # Projection annuelle : produit matrice-vecteur
        besoin_m = length_by_pose @ prob
        cout_euro = (cost_by_pose @ prob) * inflation

        agg_records.append(
            pd.DataFrame(
                {
                    "annee": years,
                    "categorie_materiau": DICT_MAT_FAMILY.get(materiau, "Indéterminé"),
                    "besoin_m": besoin_m,
                    "cout_euro": cout_euro,
                }
            )
        )

        # Backlog = besoin théorique des années passées non encore renouvelé
        backlog_m += besoin_m[is_past].sum()
        backlog_euro += cout_euro[is_past].sum()

    if not agg_records:
        return pd.DataFrame(), 0.0, 0.0

    df_annual = (
        pd.concat(agg_records)
        .groupby(["annee", "categorie_materiau"])
        .sum()
        .reset_index()
        .rename(
            columns={"besoin_m": "besoin_km", "cout_euro": "cout_renouvellement_euro"}
        )
    )
    df_annual["besoin_km"] = df_annual["besoin_km"] / 1000

    return df_annual, backlog_m / 1000, backlog_euro


def apply_catchup(df_annual_global, backlog_km, catchup_years, total_length_km):
    """
    Applique le rattrapage sur un DataFrame agrégé par année (une ligne par année).
    Retourne le taux annuel moyen sur la période (en % du linéaire total).
    """
    current_year = datetime.now().year
    mask = (df_annual_global["annee"] > current_year) & (
        df_annual_global["annee"] <= current_year + catchup_years
    )
    n_years = mask.sum()
    if n_years == 0 or backlog_km <= 0:
        return 0.0
    annual_catchup_km = backlog_km / n_years
    # On ajoute le rattrapage à chaque année de la période
    df_temp = df_annual_global.copy()
    df_temp.loc[mask, "besoin_km"] += annual_catchup_km
    mean_annual = df_temp.loc[mask, "besoin_km"].mean()
    taux = (mean_annual / total_length_km) * 100 if total_length_km > 0 else 0
    return taux


def init_renewal_tables(pg_cursor):
    """Initialise les tables avec toutes les colonnes nécessaires pour Superset."""
    pg_cursor.execute("""
        CREATE TABLE IF NOT EXISTS besoin_renouvellement (
            id SERIAL PRIMARY KEY,
            annee INTEGER NOT NULL,
            categorie_materiau TEXT,
            besoin_renouvellement_km FLOAT,
            cout_renouvellement_euro FLOAT,
            scope TEXT NOT NULL,
            file_id UUID,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    pg_cursor.execute("""
        CREATE TABLE IF NOT EXISTS indicateurs_renouvellement (
            id SERIAL PRIMARY KEY,
            file_id UUID,
            scope TEXT NOT NULL,
            longueur_totale_km FLOAT,
            backlog_total_km FLOAT,
            backlog_total_euro FLOAT,
            backlog_pct FLOAT,
            taux_sans_rattrapage_5ans_pct FLOAT,
            taux_sans_rattrapage_10ans_pct FLOAT,
            taux_sans_rattrapage_20ans_pct FLOAT,
            taux_sans_rattrapage_30ans_pct FLOAT,
            taux_avec_rattrapage_5ans_pct FLOAT,
            taux_avec_rattrapage_10ans_pct FLOAT,
            taux_avec_rattrapage_20ans_pct FLOAT,
            taux_avec_rattrapage_30ans_pct FLOAT,
            cout_moyen_km_euro FLOAT,
            horizon_ans INTEGER,
            date_calcul TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    pg_cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_be_ren_annee ON besoin_renouvellement(annee);"
    )
    pg_cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_be_ren_file_id ON besoin_renouvellement(file_id);"
    )
    pg_cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_be_ren_scope ON besoin_renouvellement(scope);"
    )


def run_renewal_pipeline(
    db_url: str,
    import_id: str,
    horizon_years: int = 50,
) -> dict:
    """
    Pipeline principal pour un import spécifique.
    Calcule et stocke toutes les métriques nécessaires à Superset.
    """
    import_id_str = str(import_id)
    scope = "individual"
    logger.info(f"🚀 Démarrage pipeline - import_id: {import_id_str}")

    engine_url = (
        db_url.replace("postgresql://", "postgresql+psycopg://", 1)
        if db_url.startswith("postgresql://")
        else db_url
    )
    engine = create_engine(engine_url)

    try:
        logger.info("📊 Chargement des canalisations...")
        df_pipes = get_pipe_data_for_renewal(engine, import_id_str)
        if df_pipes.empty:
            logger.warning(f"Aucune donnée pour {import_id_str}")
            return {}

        total_length_km = df_pipes["longueur_km"].sum()
        logger.info(f"✅ {len(df_pipes)} canalisations, {total_length_km:.1f} km")

        # Paramètres par défaut (pas de calibration)
        esl_dict = DEFAULT_ESL.copy()
        shape_dict = DEFAULT_SHAPE.copy()
        for mat in df_pipes["materiau"].unique():
            if pd.notna(mat) and mat not in esl_dict:
                esl_dict[mat] = 70
                shape_dict[mat] = 2.0
        logger.info("📋 Utilisation des valeurs par défaut Weibull.")

        # Afficher les paramètres utilisés pour diagnostic
        logger.info("🔧 Paramètres Weibull appliqués :")
        for mat in df_pipes["materiau"].unique():
            if pd.isna(mat):
                continue
            logger.info(
                f"   {mat:<15} -> shape={shape_dict.get(mat, 2.0):.2f}, scale={esl_dict.get(mat, 70):.0f} ans"
            )

        # Projection de base (agrégée par année et catégorie de matériau)
        df_base, backlog_km, backlog_euro = calculate_base_projections(
            df_pipes, esl_dict, shape_dict, horizon_years
        )
        del df_pipes  # libère le DataFrame des tronçons
        if df_base.empty:
            logger.warning("Aucune projection")
            return {}
        logger.info(
            f"📈 Projection calculée : {len(df_base)} lignes (année × catégorie), backlog {backlog_km:.1f} km"
        )

        current_year = datetime.now().year

        # --- Taux sans rattrapage : agréger d'abord par année (toutes catégories) ---
        df_annual_global = df_base.groupby("annee", as_index=False)["besoin_km"].sum()

        def average_annual_rate(period_years):
            mask = (df_annual_global["annee"] > current_year) & (
                df_annual_global["annee"] <= current_year + period_years
            )
            if mask.any():
                avg_km = df_annual_global.loc[mask, "besoin_km"].mean()
                return (avg_km / total_length_km * 100) if total_length_km > 0 else 0
            return 0.0

        taux_sans_5 = average_annual_rate(5)
        taux_sans_10 = average_annual_rate(10)
        taux_sans_20 = average_annual_rate(20)
        taux_sans_30 = average_annual_rate(30)

        # --- Taux avec rattrapage (sur données agrégées annuellement) ---
        catchup_horizons = [5, 10, 20, 30]
        taux_avec = {}
        for years in catchup_horizons:
            taux_avec[years] = apply_catchup(
                df_annual_global, backlog_km, years, total_length_km
            )

        # Coût moyen au km (sur le besoin futur total)
        total_cost = df_base["cout_renouvellement_euro"].sum()
        total_km_needed = df_base["besoin_km"].sum()
        avg_cost_per_km = total_cost / total_km_needed if total_km_needed > 0 else 0

        # Backlog en pourcentage
        backlog_pct = (backlog_km / total_length_km * 100) if total_length_km > 0 else 0

        # Stockage en base
        logger.info("💾 Sauvegarde des résultats...")
        with psycopg.connect(db_url) as conn:
            with conn.cursor() as cur:
                init_renewal_tables(cur)
                cur.execute(
                    "DELETE FROM besoin_renouvellement WHERE file_id = %s AND scope = %s",
                    (import_id_str, scope.upper()),
                )
                cur.execute(
                    "DELETE FROM indicateurs_renouvellement WHERE file_id = %s AND scope = %s",
                    (import_id_str, scope.upper()),
                )

                # Insertion des projections détaillées (besoin théorique pur)
                records = [
                    (
                        int(row.annee),
                        row.categorie_materiau,
                        float(row.besoin_km),
                        float(row.cout_renouvellement_euro),
                        scope.upper(),
                        import_id_str,
                    )
                    for row in df_base.itertuples()
                ]
                cur.executemany(
                    """
                    INSERT INTO besoin_renouvellement
                    (annee, categorie_materiau, besoin_renouvellement_km, cout_renouvellement_euro, scope, file_id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """,
                    records,
                )

                # Insertion des indicateurs agrégés
                cur.execute(
                    """
                    INSERT INTO indicateurs_renouvellement
                    (file_id, scope,
                     longueur_totale_km,
                     backlog_total_km, backlog_total_euro, backlog_pct,
                     taux_sans_rattrapage_5ans_pct,
                     taux_sans_rattrapage_10ans_pct,
                     taux_sans_rattrapage_20ans_pct,
                     taux_sans_rattrapage_30ans_pct,
                     taux_avec_rattrapage_5ans_pct,
                     taux_avec_rattrapage_10ans_pct,
                     taux_avec_rattrapage_20ans_pct,
                     taux_avec_rattrapage_30ans_pct,
                     cout_moyen_km_euro,
                     horizon_ans)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    (
                        import_id_str,
                        scope.upper(),
                        round(total_length_km, 3),
                        round(backlog_km, 3),
                        round(backlog_euro, 0),
                        round(backlog_pct, 2),
                        round(taux_sans_5, 3),
                        round(taux_sans_10, 3),
                        round(taux_sans_20, 3),
                        round(taux_sans_30, 3),
                        round(taux_avec[5], 3),
                        round(taux_avec[10], 3),
                        round(taux_avec[20], 3),
                        round(taux_avec[30], 3),
                        round(avg_cost_per_km, 0),
                        horizon_years,
                    ),
                )
                conn.commit()

        logger.info(f"""
        ==========================================================
        📊 RÉSULTATS - {scope.upper()}
        ==========================================================
        📏 Linéaire total : {total_length_km:.1f} km
        🔴 Backlog : {backlog_km:.1f} km ({backlog_pct:.1f}% du réseau)

        📈 Taux sans rattrapage (moyenne annuelle) :
            - 5 ans  : {taux_sans_5:.1f}%/an
            - 10 ans : {taux_sans_10:.1f}%/an
            - 20 ans : {taux_sans_20:.1f}%/an
            - 30 ans : {taux_sans_30:.1f}%/an

        🚀 Taux avec rattrapage du backlog lissé :
            - 5 ans  : {taux_avec[5]:.1f}%/an
            - 10 ans : {taux_avec[10]:.1f}%/an
            - 20 ans : {taux_avec[20]:.1f}%/an
            - 30 ans : {taux_avec[30]:.1f}%/an

        💶 Coût moyen du renouvellement : {avg_cost_per_km:.0f} €/km
        ==========================================================
        """)

        return {
            "longueur_totale_km": total_length_km,
            "backlog_km": backlog_km,
            "backlog_pct": backlog_pct,
            "taux_sans_rattrapage": {
                "5": taux_sans_5,
                "10": taux_sans_10,
                "20": taux_sans_20,
                "30": taux_sans_30,
            },
            "taux_avec_rattrapage": taux_avec,
            "cout_moyen_km": avg_cost_per_km,
        }

    except Exception as e:
        logger.error(f"❌ Erreur: {e}", exc_info=True)
        raise
    finally:
        engine.dispose()
