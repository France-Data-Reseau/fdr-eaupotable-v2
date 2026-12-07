# FDR Eau Potable ETL

Ce projet est un pipeline ETL léger conçu pour le traitement de données dans le cadre du cas d'usage Eau Potable porté par France Data Réseau. 


## 🚀 Fonctionnalités

- **Interface Web de dépôt** : Permet aux utilisateurs de déposer des fichiers via une interface web pour validation et intégration.
- **Validation stricte** : Utilisation de `frictionless` et `Table Schema` pour valider la structure des données (colonnes, types) avant insertion.
- **Traitement Asynchrone** : Orchestration des tâches par Celery et Redis pour ne pas bloquer l'interface utilisateur.
- **CLI** : Outil en ligne de commande pour valider des fichiers localement.
- **Dockerisé** : Environnements de développement (hot-reload) et de production (Gunicorn) prêts à l'emploi.

---

## 🛠 Architecture

- **`src/web`** : Application Flask (API et Interface).
- **`src/worker`** : Configuration Celery et définition des tâches asynchrones.
- **`src/etl`** : Logique métier pure (validation, chargement, transformation), indépendante des frameworks.
- **`src/cli`** : Point d'entrée pour l'utilisation en ligne de commande.
- **`src/core`** : Configuration centralisée et connecteurs de base de données.
- **`src/schemas`** : Définition des schémas de validation (JSON Table Schema).

---

## 📦 Installation & Démarrage

### Pré-requis
- Docker & Docker Compose
- Make (optionnel, mais recommandé)
- [uv](https://github.com/astral-sh/uv) (pour le développement local hors Docker)

### 1. Configuration initiale
Copiez le fichier d'exemple des variables d'environnement :
```bash
cp .env.example .env
```

Paramètres DB ajoutés :
- `POSTGRES_READONLY_USER` / `POSTGRES_READONLY_PASSWORD` : rôle PostgreSQL en lecture seule, créé en plus du `POSTGRES_USER`.
- `POSTGRES_SYNC_PASSWORD` : mot de passe obligatoire du rôle PostgreSQL `FDR_SYNC`, à remplacer par un secret fort avant le démarrage.
- `PGSSLMODE=require` : force les clients à utiliser TLS.
- `POSTGRES_TLS_CN` / `POSTGRES_TLS_DAYS` : paramètres du certificat auto-signé généré au premier démarrage.

La base PostgreSQL est exposée sur le port `POSTGRES_EXTERNAL_PORT` (5432 par défaut) et refuse explicitement toute connexion TCP non chiffrée (`hostnossl ... reject`).
Pour un client externe, utilisez un DSN avec `sslmode=require`.

Le certificat TLS est généré s'il est absent. Le rôle de lecture seule est créé uniquement à l'initialisation du volume de données.

La table `public.acces_collectivite` et le rôle de connexion `FDR_SYNC` sont préparés à chaque démarrage du service PostgreSQL, y compris sur un volume existant, avant l'ouverture des connexions réseau. La création est idempotente et conserve les données existantes. Aucune préparation n'est effectuée par les tâches ETL ni par un simple redémarrage du service web ou worker.

La table contient les colonnes `email` et `siren` (neuf chiffres), avec une clé primaire composée. `FDR_SYNC` dispose uniquement de `SELECT`, `INSERT`, `UPDATE` et `DELETE` sur cette table, ainsi que des droits de connexion et d'utilisation du schéma nécessaires. Aucun droit `CREATE` sur le schéma n'est ajouté. Le rôle `POSTGRES_READONLY_USER` conserve son accès en lecture pour Superset.

Le script `docker/postgres/initdb/20-create-acces-collectivite.sh` applique aussi le mot de passe configuré à chaque démarrage. Une erreur de préparation empêche le démarrage de PostgreSQL. Après ajout ou modification de `POSTGRES_SYNC_PASSWORD` dans `.env`, recréez le conteneur pour actualiser son environnement (sans supprimer le volume) :

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate db
```

Utilisez `docker-compose.dev.yml` à la place du fichier de production en développement. Pour une connexion externe, le nom du rôle est exactement `FDR_SYNC` (en majuscules).

Le test d'intégration `bash tests/test_postgres_startup.sh` vérifie la création, les droits et la conservation des données après redémarrage dans un conteneur PostgreSQL isolé, supprimé à la fin (Docker requis).

### Synchronisation des accès depuis Grist

Le workflow importable [n8n/sync-acces-collectivite.json](./n8n/sync-acces-collectivite.json) remplace les accès PostgreSQL depuis Grist à la demande, avec le rôle `FDR_SYNC`. La [procédure de configuration](./n8n/README.md) décrit les credentials n8n Community et le lien Grist qui ouvre une page de confirmation, sans connexion à n8n : la synchronisation ne démarre qu'au clic sur son bouton. Le remplacement est atomique (une seule requête SQL) ; une source vide ou invalide est refusée sans modifier les accès existants.

### 2. Démarrage (Mode Développement)
Ce mode active le **hot-reload** (Flask debug) et monte votre code local dans les conteneurs.
```bash
make up
```
L'application est accessible sur : **[http://localhost:8000](http://localhost:8000)**

### 3. Démarrage (Mode Production)
Ce mode utilise **Gunicorn** comme serveur WSGI robuste.
```bash
make up ENV=prod
```

---

## 💻 Utilisation de la CLI

Pour valider un fichier en local sans passer par Docker (nécessite `uv`) :

```bash
uv sync
uv run fdr-cli validate chemin/vers/votre/fichier.gpkg
```

---

## ⚙️ Commandes Utiles (Makefile)

Le `Makefile` simplifie les interactions courantes :

| Commande | Description |
| :--- | :--- |
| `make up` | Démarre les services (Dev par défaut) |
| `make down` | Arrête et supprime les conteneurs |
| `make logs` | Affiche les logs en temps réel |
| `make build` | Reconstruit les images Docker |
| `make shell-web` | Entre dans le conteneur Web |
| `make shell-db` | Ouvre une console `psql` sur la base de données |

*Note : Ajoutez `ENV=prod` à n'importe quelle commande pour cibler l'environnement de production.*