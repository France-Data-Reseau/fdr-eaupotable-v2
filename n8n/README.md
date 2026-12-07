# Synchronisation manuelle Grist vers PostgreSQL

Importer [sync-acces-collectivite.json](./sync-acces-collectivite.json) dans l'interface n8n (**Import from File**). Le workflow utilise uniquement des nœuds natifs disponibles dans n8n Community : Webhook, Code, If, HTTP Request, Postgres et Respond to Webhook. Aucune variable d'environnement n8n, aucun module externe ni nœud communautaire n'est nécessaire.

Le workflow est livré inactif et sans credentials. Il se déclenche depuis un lien dans Grist, compatible Grist Community sans webhook Grist : le navigateur ouvre une page n8n de confirmation, aucune connexion à n8n n'est demandée, et la synchronisation ne démarre qu'au clic sur le bouton **Lancer la synchronisation** de cette page. Une page indique ensuite le résultat. Il lit la table Grist entière, valide toutes les lignes puis remplace le contenu de `public.acces_collectivite`. Il ne recrée pas la table et ne modifie pas ses droits.

## 1. Source Grist

Dans le nœud **Configuration**, renseigner :

| Paramètre | Valeur |
| --- | --- |
| `jetonDeclenchement` | Secret aléatoire d'au moins 32 caractères, par exemple généré avec `openssl rand -hex 32`. Il sera placé dans le lien Grist |
| `gristBaseUrl` | URL HTTPS de votre instance ou de votre équipe Grist, sans `/api` ; inclure le préfixe d'organisation si votre instance en utilise un |
| `gristDocumentId` | Identifiant technique du document, disponible dans ses paramètres/API |
| `gristTableId` | Identifiant technique de la table des accès |
| `emailColumnId` | Identifiant technique de la colonne email |
| `sirenColumnId` | Identifiant technique de la colonne SIREN |

Configurer les deux colonnes Grist en **Texte**. Chaque ligne doit contenir un email au format simple `nom@domaine.tld` et un SIREN de neuf chiffres. Les SIREN numériques, listes et références Grist ne sont pas acceptés : le texte conserve les zéros initiaux. Les espaces en début et fin sont retirés ; la casse des emails est conservée. Les autres colonnes sont ignorées.

Une table vide, une ligne invalide, une réponse API inattendue ou un doublon `(email, siren)` fait échouer la synchronisation **avant toute écriture**. Les erreurs de validation indiquent l'identifiant de ligne, sans recopier l'email.

La requête `GET /api/docs/{docId}/tables/{tableId}/records` ne contient ni filtre ni limite et lit toutes les lignes visibles par la clé API. Utiliser un compte Grist dédié ayant accès en lecture à **toute** la table : des règles d'accès masquant des lignes produiraient un remplacement incomplet que n8n ne peut pas détecter. Une vue filtrée dans l'interface n'a pas d'effet sur cette lecture.

## 2. Credentials n8n

Créer et associer deux credentials dans l'interface. Ne pas coller la clé API Grist ni le mot de passe PostgreSQL dans le JSON du workflow.

Le nœud **Lien Grist** n'a pas de credential : un lien cliqué ne peut pas envoyer d'en-tête d'authentification. Il est protégé par le paramètre `jeton` de l'URL, vérifié par **Configuration** avant toute lecture ou écriture.

### Lecture Grist : Header Auth

Dans **Lire toute la table Grist**, choisir un credential **Header Auth** :

- **Name** : `Authorization`.
- **Value** : `Bearer <clé API du compte Grist dédié>`.

Créer la clé dans les paramètres du compte Grist. Les redirections HTTP ne sont pas suivies : renseigner directement l'URL HTTPS finale de l'API.

### PostgreSQL : Postgres

Dans **Remplacer acces_collectivite**, associer un credential **Postgres** :

- **Host** : adresse de PostgreSQL joignable depuis l'hébergement n8n. Le nom Docker `db` ne convient que si n8n partage ce réseau.
- **Port** : port exposé (`POSTGRES_EXTERNAL_PORT`, 5432 par défaut).
- **Database** : valeur de `POSTGRES_DB` (`fdr_db` par défaut).
- **User** : **`FDR_SYNC`**, exactement en majuscules ; ce n'est pas `sync`.
- **Password** : valeur de `POSTGRES_SYNC_PASSWORD` de votre déploiement.
- **SSL** : **Require**. PostgreSQL refuse les connexions TCP non chiffrées.
- **CA Certificate** : certificat de l'autorité de confiance, ou certificat auto-signé du serveur ; utiliser un hôte correspondant au certificat. Conserver **Ignore SSL Issues (Insecure)** désactivé.

Le compte `FDR_SYNC` est déjà préparé par le démarrage PostgreSQL du projet. Pas de droit `TRUNCATE` ou `CREATE` supplémentaire à accorder. Restreindre l'accès réseau PostgreSQL à l'hôte n8n (ou utiliser son tunnel SSH), plutôt que l'ouvrir à tous.

## 3. Lien de synchronisation dans Grist

1. Publier/activer le workflow n8n et copier la **Production URL** du nœud **Lien Grist**, par exemple `https://n8n.example.org/webhook/grist-sync-acces-collectivite`.
2. Dans Grist, créer une petite table de commande, par exemple `Synchronisation`, avec une seule ligne.
3. Ajouter une colonne `Lien` de type **Texte**, avec le format de cellule **Lien hypertexte** (HyperLink), et cette formule :

   ```python
   "Synchroniser les accès https://n8n.example.org/webhook/grist-sync-acces-collectivite?jeton=<jetonDeclenchement>"
   ```

   Grist affiche le texte avant l'URL comme libellé cliquable. Le lien s'ouvre dans un nouvel onglet.
4. Ajouter éventuellement ce tableau dans une page du document, à côté de la table des accès.

Le clic sur le lien **ne lance rien** : il ouvre une page de confirmation qui rappelle que les accès absents de Grist seront supprimés. Seul le bouton **Lancer la synchronisation** de cette page lance la synchronisation ; pour annuler, fermer l'onglet. Techniquement, le lien fait un `GET` (sans effet), le bouton envoie un `POST` avec `confirmation=oui` sur la même URL.

Après le clic sur le bouton, l'onglet attend la fin de l'exécution, puis affiche :

- **Synchronisation terminée** avec le nombre d'accès dans Grist, ajoutés et supprimés ;
- ou **Synchronisation non effectuée** avec la raison (table vide, ligne invalide, doublon, lecture Grist impossible, erreur PostgreSQL, lien invalide). Dans ce cas, PostgreSQL n'est pas modifié.

**Sécurité du jeton.** Toute personne qui connaît l'URL complète peut afficher la page de confirmation et lancer une synchronisation, sans pouvoir choisir les données : le workflow relit toujours la table Grist configurée. Restreindre la lecture de la colonne `Lien` (ou de la table de commande) aux personnes autorisées avec les **règles d'accès** Grist. Ne pas partager le lien hors de Grist. L'URL peut apparaître dans l'historique du navigateur et les journaux du reverse proxy n8n. En cas de fuite, changer `jetonDeclenchement` dans n8n puis la formule Grist : l'ancien lien renvoie alors **Accès refusé** (HTTP 403).

Une synchronisation n'est jamais anodine : elle peut **supprimer des accès** dans PostgreSQL (par exemple si des lignes ont été retirées de Grist par erreur). C'est pourquoi une simple ouverture du lien, y compris par un outil qui ouvre automatiquement les liens (aperçu de lien d'une messagerie, analyseur antivirus de liens, préchargement du navigateur), affiche seulement la page de confirmation, sans lire Grist ni écrire dans PostgreSQL. Ces outils n'envoient pas de `POST` ; le bouton de confirmation reste une action humaine. Une personne qui possède le jeton peut en revanche envoyer ce `POST` directement : le jeton reste à protéger. Après une synchronisation, ne pas recharger la page de résultat : le navigateur proposerait de renvoyer le formulaire, ce qui relancerait la synchronisation.

## 4. Écriture et erreurs

Le nœud Postgres exécute **une seule instruction SQL** (pas de requêtes multiples), donc atomique par nature, avec les lignes validées passées en paramètre JSON `$1` et non concaténées :

1. Suppression des couples `email`/`siren` absents de Grist (rien n'est supprimé si la source est vide).
2. Ajout des couples nouveaux (`ON CONFLICT DO NOTHING` pour ceux déjà présents).
3. Un résultat contenant `lignes_source`, `lignes_ajoutees`, `lignes_supprimees` et `synchronise_le`, affiché dans la page de succès.

À la fin, la table PostgreSQL contient exactement les couples de Grist. Conserver un seul item contenant toutes les lignes. Ne pas séparer la requête en plusieurs nœuds, ni remplacer le paramètre SQL par une expression interpolée. Si une ligne est refusée par PostgreSQL, rien n'est modifié. Les lecteurs voient l'ancien état ou le nouvel état, jamais une table partiellement chargée.

Le nœud **Lien Grist** accepte `GET` et `POST`. Les deux sorties mènent à **Configuration**, qui vérifie le jeton (même pour l'affichage de la confirmation), puis **Confirmation recue ?** oriente vers la **Page de confirmation** tant que le formulaire n'a pas envoyé `confirmation=oui`. Ne pas supprimer ce nœud If : le lien lancerait alors la synchronisation dès son ouverture.

Les nœuds **Configuration**, **Lire toute la table Grist**, **Valider avant remplacement** et **Remplacer acces_collectivite** utilisent leur sortie d'erreur (**On Error → Continue (using error output)**) vers **Page d'erreur**. Ce routage sert uniquement à afficher le message : une erreur arrête toujours la chaîne avant l'écriture ou annule l'instruction SQL. La page est renvoyée avec le code HTTP 403 pour un jeton invalide et 500 pour les autres erreurs. Le message est échappé en HTML et tronqué ; les erreurs de l'API Grist sont résumées par leur code HTTP. Dans la liste des exécutions n8n, ces cas apparaissent comme réussis : le détail se trouve dans la page affichée.

Éviter les clics simultanés et attendre le résultat avant de modifier la source ou de relancer. Le reverse proxy n8n doit laisser assez de temps à l'exécution (60 s pour la lecture Grist, plus l'écriture PostgreSQL).

Le workflow désactive la sauvegarde des données d'exécution (succès, erreur et exécutions manuelles) pour éviter de conserver les emails et le jeton de l'URL. Les détails restent visibles pendant un test manuel dans l'éditeur ; ne pas épingler ces données. Si vous activez temporairement leur sauvegarde pour diagnostiquer un problème, en limiter l'accès et la rétention, puis la désactiver et supprimer les données sauvegardées.

## 5. Vérification après import

Tester d'abord avec un document et une base de test, pas avec les accès réels :

1. Associer les deux credentials, renseigner **Configuration** et cliquer **Listen for test event** sur **Lien Grist**.
2. Ouvrir la **Test URL** n8n dans le navigateur, avec `?jeton=<jetonDeclenchement>` à la fin. Vérifier que la page de confirmation s'affiche et que PostgreSQL n'a pas changé.
3. Cliquer **Lancer la synchronisation** (en mode test, relancer **Listen for test event** avant ce clic, car l'écoute ne capte qu'un appel). Vérifier que la page affiche **Synchronisation terminée**, que le nombre d'accès dans Grist correspond à la table source et que PostgreSQL contient exactement les couples attendus.
4. Retester avec un SIREN texte commençant par zéro, un couple déjà présent dans PostgreSQL et un email contenant une apostrophe : les données doivent être conservées fidèlement.
5. Tester une table vide, un doublon et un SIREN invalide : la page doit afficher **Synchronisation non effectuée** et les accès PostgreSQL précédents doivent rester intacts.
6. Ouvrir l'URL sans jeton ou avec un jeton faux : la page doit afficher **Accès refusé** (HTTP 403), sans page de confirmation.
7. Publier/activer le workflow, mettre la **Production URL** dans la formule Grist, cliquer le lien puis le bouton. Modifier ensuite un accès dans Grist, ouvrir le lien **sans cliquer le bouton** : PostgreSQL ne doit pas changer.

Les tests locaux du workflow se lancent avec `node --test tests/test_n8n_sync_acces_collectivite.cjs`. Le test SQL utilise une base PostgreSQL 16 jetable dans Docker et ne touche pas les services du projet.

Références : [format Lien hypertexte Grist](https://support.getgrist.com/col-types/#hyperlinks), [règles d'accès Grist](https://support.getgrist.com/access-rules/), [API Grist](https://support.getgrist.com/api/), [nœud Postgres n8n](https://docs.n8n.io/integrations/builtin/app-nodes/n8n-nodes-base.postgres/).
