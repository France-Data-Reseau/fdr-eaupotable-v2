import json
import logging
import os
import sqlite3
from collections import Counter, defaultdict

from frictionless import Resource, Schema

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
SCHEMA_DIR = os.path.join(BASE_DIR, "schemas")

PIPELINE_CONFIG = {
    "eau_potable — aep_canalisation": "canalisation",
    "aep_perimetre": "perimetre",
    "eau_potable — aep_reparation": "reparation",
}

# Colonnes strictement nécessaires pour que transform.py fonctionne.
# Leur absence ou un type invalide bloque le pipeline (niveaux 2 et 3 refusés).
REQUIRED_COLUMNS_FOR_TRANSFORM = {
    "eau_potable — aep_canalisation": [
        "fid",
        "geom",
        "type_reseau",
        "fictif",
        "etat_service",
        "insee_commune",
        "precision_xy",
        "precision_z",
        "an_pose_sup",
        "an_pose_inf",
        "an_abandon_sup",
        "an_abandon_inf",
        "materiau",
        "diametre_equivalent",
        "forme",
        "id_aep_canalisation",
    ],
    "aep_perimetre": [
        "fid",
        "geom",
        "Id_perimetre",
        "N° SIREN",
        "Nom de la collectivité de l'entité de gestion à laquelle la commune adhère",
        "Identifiant SISPEA de la collectivité de l'entité de gestion à laquelle la commune adhère",
        "etat_service",
        "type_perimetre_gestion",
    ],
    "eau_potable — aep_reparation": [
        "fid",
        "geom",
        "idReparation",
        "supportIncident",
        "dateIntervention",
        "qualiteGeolocalisation",
        "materiau",
        "diametreNominal",
        "datePose",
        "emplacement",
        "type",
        "causeProbable",
    ],
}

# Libellés des types d'erreur frictionless (error.type) affichés dans le rapport
ERROR_LABELS = {
    "type-error": "Type invalide",
    "constraint-error": "Valeur hors contrainte",
    "primary-key": "Clé primaire en doublon",
    "unique-error": "Valeur en doublon",
    "missing-cell": "Cellule manquante",
    "extra-cell": "Cellule en trop",
    "blank-row": "Ligne vide",
}

# Nombre maximal d'exemples de valeurs conservés par (champ, type d'erreur)
MAX_SAMPLES = 5


def _sub_schema(schema_data: dict, available_cols: list) -> Schema:
    """
    Schéma restreint aux colonnes réellement présentes dans la table.
    Sans cela, frictionless signalerait une « cellule manquante » sur CHAQUE ligne
    pour chaque colonne optionnelle absente (déjà traitée comme avertissement).
    """
    available = set(available_cols)
    descriptor = {
        k: v
        for k, v in schema_data.items()
        if k not in ("fields", "primaryKey", "foreignKeys")
    }
    descriptor["fields"] = [
        f for f in schema_data.get("fields", []) if f["name"] in available
    ]

    primary_key = schema_data.get("primaryKey")
    if primary_key:
        pk = [primary_key] if isinstance(primary_key, str) else list(primary_key)
        if all(c in available for c in pk):
            descriptor["primaryKey"] = pk
    return Schema.from_descriptor(descriptor)


def _count_errors(rows, header: list, schema_obj: Schema):
    """
    Valide les lignes une par une et AGRÈGE les erreurs.
    Correction 07_10_26
    `Resource.validate()` s'arrêtait par défaut à 1 000 erreurs, on ne garde ici
    qu'un compteur et quelques exemples par couple (champ, type d'erreur)
    Retourne (counts, samples) :
        counts  : Counter {(champ, type_erreur): nombre}
        samples : {(champ, type_erreur): [jusqu'à MAX_SAMPLES valeurs distinctes]}
    """
    counts: Counter = Counter()
    samples: dict = defaultdict(list)

    with Resource(data=[header, *rows], schema=schema_obj) as resource:
        # Erreurs d'en-tête : les colonnes absentes sont déjà gérées en amont
        for error in resource.header.errors:
            if error.type in (
                "label-error",
                "missing-label",
                "incorrect-label",
                "duplicate-label",
                "blank-label",
            ):
                continue
            counts[
                (getattr(error, "field_name", None) or "Structure/Général", error.type)
            ] += 1

        # Une erreur de clé primaire est une erreur de LIGNE (la clé peut couvrir plusieurs
        # colonnes) : frictionless ne renseigne ni field_name ni cell. On la rattache donc
        # aux colonnes de la clé et on relit la valeur en doublon dans la ligne.
        pk_fields = list(schema_obj.primary_key or [])
        pk_label = " + ".join(pk_fields)

        for row in resource.row_stream:  # une ligne à la fois : rien n'est conservé
            for error in row.errors:
                if error.type == "primary-key" and pk_fields:
                    field = pk_label
                    values = tuple(row.get(f) for f in pk_fields)
                    cell = values[0] if len(values) == 1 else values
                else:
                    field = getattr(error, "field_name", None) or "Structure/Général"
                    cell = getattr(error, "cell", None)
                key = (field, error.type)
                counts[key] += 1
                sample = samples[key]
                if len(sample) < MAX_SAMPLES and cell not in sample:
                    sample.append(cell)

    return counts, samples


def validate_file(filepath: str) -> dict:
    """
    Valide le GeoPackage et retourne un rapport enrichi avec le niveau de
    permissivité accordé.

    Niveaux retournés dans results["level"] :
        1 — Schéma complet respecté (toutes tables, toutes colonnes, tous types).
            Données éligibles aux statistiques globales.
        2 — Colonnes minimales OK, mais des colonnes optionnelles sont absentes
            ou ont des erreurs de type (exclues du chargement).
            Données éligibles aux statistiques globales.
        None — Au moins une colonne requise pour transform est absente ou invalide.
                Pipeline bloqué.

    results["valid"] : True pour niveaux 1/2, False pour None.

    results["columns_to_skip"] : dict {sqlite_table_name: [col, ...]}
        Colonnes optionnelles invalides ou absentes à exclure du chargement.
        Vide pour le niveau 1.

    Les erreurs de contenu sont comptées exhaustivement (pas de limite à 1 000)
    et regroupées par champ et par type d'erreur.
    """
    results = {
        "valid": True,
        "level": 1,
        "errors": [],  # erreurs bloquantes (colonnes requises)
        "warnings": [],  # avertissements non-bloquants (colonnes optionnelles)
        "columns_to_skip": {},
    }

    if not os.path.exists(filepath):
        results["valid"] = False
        results["level"] = None
        results["errors"].append(
            {
                "table": "Système",
                "message": "Fichier introuvable sur le serveur.",
            }
        )
        return results

    abs_gpkg_path = os.path.abspath(filepath)

    # Flags pour déterminer le niveau en fin de boucle
    has_blocking_issues = False  # colonne requise absente ou invalide → rejet
    has_missing_optional = (
        False  # colonne optionnelle structurellement absente → niveau 2
    )
    has_invalid_optional = (
        False  # colonne optionnelle présente mais type invalide → niveau 2
    )

    for table_name, schema_file in PIPELINE_CONFIG.items():
        schema_path = os.path.join(SCHEMA_DIR, f"{schema_file}.json")
        if not os.path.exists(schema_path):
            continue

        required_cols = set(REQUIRED_COLUMNS_FOR_TRANSFORM.get(table_name, []))

        try:
            with open(schema_path, "r", encoding="utf-8") as f:
                schema_data = json.load(f)
            target_columns = [field["name"] for field in schema_data.get("fields", [])]

            conn = sqlite3.connect(abs_gpkg_path)
            try:
                # ── Existence de la table ────────────────────────────────────
                table_exists = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()

                if not table_exists:
                    # Toutes les colonnes requises de cette table sont manquantes
                    has_blocking_issues = True
                    for col in required_cols:
                        results["errors"].append(
                            {
                                "table": table_name,
                                "message": f"Table absente — colonne requise **{col}** introuvable.",
                            }
                        )
                    continue

                # ── Colonnes réelles ─────────────────────────────────────────
                actual_columns = [
                    info[1]
                    for info in conn.execute(f'PRAGMA table_info("{table_name}")')
                ]

                missing_cols = [c for c in target_columns if c not in actual_columns]
                missing_required = [c for c in missing_cols if c in required_cols]
                missing_optional = [c for c in missing_cols if c not in required_cols]

                # Colonnes requises absentes → bloquant
                if missing_required:
                    has_blocking_issues = True
                    for col in missing_required:
                        results["errors"].append(
                            {
                                "table": table_name,
                                "message": f"Colonne requise **{col}** manquante dans la table.",
                            }
                        )

                # Colonnes optionnelles absentes → niveau 2
                if missing_optional:
                    has_missing_optional = True
                    for col in missing_optional:
                        results["warnings"].append(
                            {
                                "table": table_name,
                                "message": f"Colonne optionnelle **{col}** absente (données partielles).",
                            }
                        )
                    results["columns_to_skip"].setdefault(table_name, []).extend(
                        missing_optional
                    )

                # ── Validation du contenu (types / contraintes) ──────────────
                available_cols = [c for c in target_columns if c in actual_columns]
                if not available_cols:
                    continue

                cols_query = ", ".join([f'"{c}"' for c in available_cols])

                # Lignes en listes
                # Les entiers 0/1 sont convertis en texte pour que frictionless les lise
                # comme booléens ; les autres types natifs (int, float, None) sont conservés,
                # sinon frictionless valide des chaînes et ne lève jamais d'erreur de type.
                conn.row_factory = lambda cur, row: [
                    str(val) if isinstance(val, int) and val in (0, 1) else val
                    for val in row
                ]
                rows = conn.execute(
                    f'SELECT {cols_query} FROM "{table_name}"'
                ).fetchall()
            finally:
                conn.close()

            n_rows = len(rows)
            counts, samples = _count_errors(
                rows, available_cols, _sub_schema(schema_data, available_cols)
            )
            del rows  # libère la mémoire avant de traiter la table suivante

            logger.info(
                f"🔎 [{table_name}] {n_rows} ligne(s) contrôlée(s), "
                f"{sum(counts.values())} erreur(s) de contenu."
            )

            # ── Restitution : une ligne de rapport par (champ, type d'erreur) ──
            for (field, err_code), count in sorted(
                counts.items(), key=lambda kv: (-kv[1], kv[0])
            ):
                err_type = ERROR_LABELS.get(
                    err_code, err_code.replace("-", " ").capitalize()
                )
                values = [
                    f"'{v}'" if v is not None else "VIDE"
                    for v in samples.get((field, err_code), [])
                ]
                sample = ", ".join(values)
                on_rows = f" sur {n_rows} ligne(s)" if n_rows else ""

                # Une erreur sans champ (clé primaire, ligne vide…) est structurelle → bloquante
                if (
                    field in required_cols
                    or field == "Structure/Général"
                    or any(f in required_cols for f in field.split(" + "))
                ):
                    has_blocking_issues = True
                    msg = (
                        f"Champ requis **{field}** : {count} erreur(s){on_rows} "
                        f"de type '{err_type}'."
                    )
                    if values:
                        msg += f" (Exemples : {sample})"
                    results["errors"].append({"table": table_name, "message": msg})
                else:
                    has_invalid_optional = True
                    results["columns_to_skip"].setdefault(table_name, []).append(field)
                    msg = (
                        f"Champ optionnel **{field}** : {count} erreur(s){on_rows} "
                        f"de type '{err_type}' — colonne exclue du chargement."
                    )
                    if values:
                        msg += f" (Exemples : {sample})"
                    results["warnings"].append({"table": table_name, "message": msg})

        except sqlite3.OperationalError as e:
            has_blocking_issues = True
            results["errors"].append(
                {
                    "table": table_name,
                    "message": f"Erreur de lecture SQL : {str(e)}",
                }
            )
        except Exception as e:
            has_blocking_issues = True
            logger.exception(f"❌ Erreur de validation sur {table_name}")
            results["errors"].append(
                {
                    "table": table_name,
                    "message": str(e) or "Erreur de traitement inconnue",
                }
            )

    # ── Détermination du niveau final ────────────────────────────────────────
    results["columns_to_skip"] = {
        t: list(dict.fromkeys(cols)) for t, cols in results["columns_to_skip"].items()
    }

    if has_blocking_issues:
        results["valid"] = False
        results["level"] = None
        logger.warning(
            "🚫 Validation échouée : colonnes requises absentes ou invalides."
        )
    elif has_missing_optional or has_invalid_optional:
        # Des colonnes optionnelles sont soit absentes, soit invalides
        results["level"] = 2
        if has_missing_optional:
            logger.info("📊 Niveau 2 — Colonnes optionnelles manquantes.")
        else:
            logger.info("📊 Niveau 2 — Colonnes optionnelles invalides exclues.")
    else:
        results["level"] = 1
        logger.info("📊 Niveau 1 — Schéma complet respecté. Pipeline intégral.")

    return results
