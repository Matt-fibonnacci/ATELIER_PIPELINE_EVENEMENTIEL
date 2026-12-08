# 📜 Contrat d'interface — v1

> Source de vérité partagée par l'API, le worker, la plateforme et la CI.
> À remplir **ensemble** en séquence 0, puis à valider dans l'issue « Contrat d'interface v1 »
> (template `📜 Contrat d'interface`). Toute modification ultérieure passe par une PR relue
> par les rôles concernés.
>
> Validé par : API ☐ · Worker ☐ · Plateforme ☐ · CI & Ops ☐

## Flux général

```
Client ──POST /upload──▶ API ──put_object──▶ S3 `uploads`
                          │
                          ├──put_item (PENDING)──▶ DynamoDB `results`
                          └──send_message──▶ SQS `jobs` ──▶ Worker ──update_item (DONE/FAILED)──▶ DynamoDB `results`
                                               │
                                               └── après 3 échecs ──▶ SQS `jobs-dlq`
Client ──GET /status/<job_id>──▶ API ──get_item──▶ DynamoDB `results`
```

## Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` |
| Queue SQS | `jobs` (visibility timeout : `30` s, long polling : `20` s) |
| Dead-letter queue | `jobs-dlq`, `maxReceiveCount=3` |
| Table DynamoDB | `results`, clé de partition `job_id` (S), pas de clé de tri |
| Clé S3 d'un fichier | `<job_id>/<nom_du_fichier_original>` |

> Les ressources sont créées par la plateforme au démarrage (script d'init Floci).
> L'API et le worker **ne créent pas** de ressources : ils échouent proprement si elles manquent.

## Message SQS (JSON, publié par l'API)

| Champ | Type | Remarque |
|---|---|---|
| `version` | int | version du format, `1` pour ce contrat |
| `job_id` | string | UUID v4 généré par l'API |
| `bucket` | string | toujours `uploads` en v1 |
| `key` | string | clé S3 du fichier |
| `filename` | string | nom original du fichier |
| `content_type` | string | type MIME envoyé par le client |
| `size_bytes` | int | taille du fichier |
| `submitted_at` | string | date ISO 8601 en UTC |

```json
{
  "version": 1,
  "job_id": "3f2b8c1e-7a4d-4e9b-9c11-5d6e2f8a0b42",
  "bucket": "uploads",
  "key": "3f2b8c1e-7a4d-4e9b-9c11-5d6e2f8a0b42/rapport.csv",
  "filename": "rapport.csv",
  "content_type": "text/csv",
  "size_bytes": 20480,
  "submitted_at": "2026-12-08T10:30:00Z"
}
```

## Item DynamoDB (`results`)

| Attribut | Type | Écrit par | Remarque |
|---|---|---|---|
| `job_id` | S | API | clé de partition |
| `status` | S | API puis worker | valeurs possibles : `PENDING`, `PROCESSING`, `DONE`, `FAILED` |
| `filename` | S | API | nom original du fichier |
| `s3_key` | S | API | même valeur que `key` dans le message |
| `created_at` | S | API | date ISO 8601 en UTC |
| `updated_at` | S | API puis worker | mis à jour à chaque changement de statut |
| `attempts` | N | worker | nombre de tentatives de traitement |
| `result` | M | worker | présent seulement si `DONE` (contenu défini par le worker) |
| `error` | S | worker | présent seulement si `FAILED` (code d'erreur, ex. `s3_object_not_found`) |

Cycle de vie du statut : `PENDING` (API) → `PROCESSING` (worker) → `DONE` ou `FAILED` (worker).

## API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | `multipart/form-data`, champ `file` | `202` `{"job_id": "…", "status": "PENDING"}` · `400` fichier absent · `413` fichier > `MAX_UPLOAD_MB` · `503` S3/SQS/DynamoDB injoignable |
| `GET /status/<job_id>` | — | `200` item DynamoDB en JSON · `404` `{"error": "job_not_found"}` |
| `GET /healthz` | — | `200` `{"status": "ok"}` (le processus répond, sans vérifier Floci) |
| `GET /metrics` | — | `200` format texte Prometheus |

Format des erreurs : toujours `{"error": "<code>", "detail": "<message lisible>"}`.

## Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | statut `DONE` + `result`, **message supprimé** de la queue |
| Fichier S3 absent | statut `FAILED`, `error = "s3_object_not_found"`, **message supprimé** (inutile de réessayer) |
| Message illisible (JSON invalide, champ manquant, `version` inconnue) | log en `ERROR`, **message non supprimé** → part en `jobs-dlq` après 3 réceptions |
| Erreur temporaire (Floci/DynamoDB injoignable) | **message non supprimé** → réessayé après le visibility timeout, puis `jobs-dlq` après 3 réceptions |

## Métriques Prometheus

| Service | Port | Métriques |
|---|---|---|
| API | `8000` (`/metrics`) | `api_requests_total{method,route,status}` (counter) · `api_request_duration_seconds{route}` (histogram) · `api_jobs_published_total` (counter) |
| Worker | `8001` (`/metrics`) | `worker_messages_received_total` (counter) · `worker_jobs_processed_total{status="done\|failed"}` (counter) · `worker_job_duration_seconds` (histogram) · `worker_last_success_timestamp_seconds` (gauge) |

> La plateforme configure Prometheus pour scraper `api:8000` et `worker:8001` sur le réseau interne.

## Configuration commune

| Variable | Défaut |
|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` |
| `AWS_REGION` | `us-east-1` |
| `S3_BUCKET` | `uploads` |
| `SQS_QUEUE_NAME` | `jobs` |
| `DYNAMODB_TABLE` | `results` |
| `API_PORT` | `8000` |
| `WORKER_METRICS_PORT` | `8001` |
| `MAX_UPLOAD_MB` | `10` |
| `SQS_WAIT_TIME_SECONDS` | `20` |
| `LOG_LEVEL` | `INFO` |

**Secrets** :
- Noms des Docker secrets : `aws_access_key_id` et `aws_secret_access_key`.
- Chemin de lecture : `/run/secrets/<nom_du_secret>`.
- En développement local (hors Swarm), repli sur les variables `AWS_ACCESS_KEY_ID` et `AWS_SECRET_ACCESS_KEY`.
- Si ni le secret ni la variable n'existent, le service **refuse de démarrer** (log `ERROR` explicite, code de sortie `1`).
- Avec Floci, n'importe quelle valeur est acceptée (ex. `test`), mais on passe quand même par les secrets pour rester proche de la prod.
 