"""
Table `acces_collectivite` (email, siren) : qui peut voir quelle collectivité dans Superset.

Elle est lue par la règle RLS  avec le compte PostgreSQL de
Superset (fdr_readonly). Ce module se limite à :
  1. créer la table si elle n'existe pas ;
  2. donner le droit de lecture (SELECT) au compte de Superset.

Il ne remplit pas la table : besoin de synchronisation avec Grist

Appels :
  - automatiquement en fin d'intégration (worker/tasks.py, non bloquant) ;
  - à la main :  python -m fdr_etl.etl.acces_collectivite

Variables d'environnement
  DATABASE_URL       connexion avec droits d'écriture (celle de l'ETL)
  SUPERSET_DB_ROLE   compte PostgreSQL de Superset (défaut : fdr_readonly)
"""

from __future__ import annotations

import logging
import os
import sys

import psycopg
from psycopg import sql

logger = logging.getLogger(__name__)

DDL = """
CREATE TABLE public.acces_collectivite (
    email  TEXT NOT NULL,
    siren  TEXT NOT NULL CHECK (siren ~ '^[0-9]{9}$'),
    PRIMARY KEY (email, siren)
);
"""


def preparer_table(db_url: str) -> dict:
    """
    Crée la table et donne SELECT au compte de Superset

    Retourne {"table_creee": bool, "lisible_par_superset": bool}.
    """
    role = os.getenv("SUPERSET_DB_ROLE", "fdr_readonly")
    with psycopg.connect(db_url, autocommit=True) as conn, conn.cursor() as cur:
        # 1. Table
        cur.execute("SELECT to_regclass('public.acces_collectivite') IS NOT NULL")
        table_creee = not cur.fetchone()[0]
        if table_creee:
            cur.execute(DDL)
            logger.info("Table acces_collectivite créée.")

        # 2. Droit de lecture pour Superset
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        if not cur.fetchone():
            logger.warning(
                f"Rôle PostgreSQL « {role} » introuvable : aucun droit de lecture accordé."
            )
            return {"table_creee": table_creee, "lisible_par_superset": False}

        verif = "SELECT has_table_privilege(%s, 'public.acces_collectivite', 'SELECT')"
        cur.execute(verif, (role,))
        if cur.fetchone()[0]:
            return {"table_creee": table_creee, "lisible_par_superset": True}

        try:
            cur.execute(
                sql.SQL("GRANT SELECT ON public.acces_collectivite TO {}").format(
                    sql.Identifier(role)
                )
            )
        except psycopg.errors.InsufficientPrivilege:
            # Compte non propriétaire de la table : le droit est revérifié juste après.
            pass
        cur.execute(verif, (role,))
        lisible = cur.fetchone()[0]
        if lisible:
            logger.info(f"Droit SELECT accordé à {role} sur acces_collectivite.")
        else:
            logger.warning(
                f"{role} ne peut pas lire acces_collectivite et le compte de l'ETL ne peut pas lui "
                "donner ce droit : GRANT à faire par un administrateur, sinon la RLS échouera."
            )
        return {"table_creee": table_creee, "lisible_par_superset": lisible}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit("Variable d'environnement manquante : DATABASE_URL")
    print(preparer_table(url))
