# 📜 Contrat d'interface — v1.1

> Source de vérité partagée par l'API, le worker, la plateforme et la CI.
> Toute modification passe par une PR relue par les rôles concernés.
>
> Validé par : API ☐ · Worker ☐ · Plateforme ☐ · CI & Ops ☐
>
> **v1.1** : alignement sur le code livré, les tests unitaires, `tests/e2e.sh` et `scripts/check.sh`
> (métriques, port du worker, item DynamoDB, `/healthz`, variables d'environnement).

## Flux général

```
Client ──POST /upload──▶ API ──put_object──▶ S3 `uploads`
                          │
                          ├──put_item (PENDING)──▶ DynamoDB `results`
                          └──send_message──▶ SQS `jobs` ──▶ Worker ──put_item (DONE/FAILED)──▶ DynamoDB `results`
                                               │
                                               └── après 3 réceptions ──▶ SQS `jobs-dlq`
Client ──GET /status/<job_id>──▶ API ──get_item──▶ DynamoDB `results`
```

## Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` |
| Queue SQS | `jobs` (visibility timeout par défaut : `30` s ; long polling du worker : `10` s) |
| Dead-letter queue | `jobs-dlq`, `RedrivePolicy` `maxReceiveCount=3` |
| Table DynamoDB | `results`, clé de partition `job_id` (S), pas de clé de tri |
| Clé S3 d'un fichier | `<job_id>/<filename>` (`filename` nettoyé par `secure_filename`) |

> Les ressources sont créées par la plateforme (`infra/init/init-aws.sh`, idempotent).
> L'API et le worker **ne créent pas** de ressources : ils échouent proprement si elles manquent.

## Message SQS (JSON, publié par l'API)

| Champ | Type | Lu par le worker | Remarque |
|---|---|---|---|
| `job_id` | string | **obligatoire** | UUID v4 généré par l'API |
| `bucket` | string | **obligatoire** | `uploads` |
| `key` | string | **obligatoire** | clé S3 du fichier |
| `submitted_at` | string | optionnel | date ISO 8601 UTC, recopiée dans l'item final |
| `version` | int | non | `1` |
| `filename` | string | non | nom du fichier (nettoyé) |
| `content_type` | string | non | type MIME envoyé par le client |
| `size_bytes` | int | non | taille du fichier |

```json
{
  "version": 1,
  "job_id": "3f2b8c1e-7a4d-4e9b-9c11-5d6e2f8a0b42",
  "bucket": "uploads",
  "key": "3f2b8c1e-7a4d-4e9b-9c11-5d6e2f8a0b42/rapport.txt",
  "filename": "rapport.txt",
  "content_type": "text/plain",
  "size_bytes": 20480,
  "submitted_at": "2026-12-08T10:30:00+00:00"
}
```

## Item DynamoDB (`results`)

L'API écrit l'item `PENDING` ; le worker le **remplace** (`put_item`) par l'item `DONE` ou `FAILED`.

| Attribut | Type | `PENDING` (API) | `DONE` (worker) | `FAILED` (worker) |
|---|---|---|---|---|
| `job_id` | S | ✅ | ✅ | ✅ |
| `status` | S | `PENDING` | `DONE` | `FAILED` |
| `filename` | S | ✅ | ✅ | |
| `submitted_at` | S | ✅ | ✅ (si présent dans le message) | |
| `s3_key`, `created_at`, `updated_at` | S | ✅ | | |
| `lines`, `words`, `bytes` | N | | ✅ | |
| `sha256` | S | | ✅ | |
| `processed_at` | S | | ✅ | ✅ |
| `error` | S | | | ✅ message lisible (ex. fichier introuvable) |

Cycle de vie : `PENDING` (API) → `DONE` ou `FAILED` (worker).

## API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | `multipart/form-data`, champ `file` | `202` `{"job_id": "…", "status": "PENDING"}` · `400` fichier absent · `413` fichier > 10 Mo · `503` S3/SQS/DynamoDB injoignable |
| `GET /status/<job_id>` | — | `200` item DynamoDB en JSON (nombres en entiers) · `404` `job_not_found` · `503` DynamoDB injoignable |
| `GET /healthz` | — | `200` `{"status": "ok", "version": "<APP_VERSION>"}` si le bucket est joignable (`head_bucket`) · `503` `{"status": "error", "version": "…"}` sinon |
| `GET /metrics` | — | `200` format texte Prometheus |

Format des erreurs : `{"error": "<code>", "detail": "<message lisible>"}`
(codes : `file_missing`, `file_too_large`, `aws_unavailable`, `job_not_found`).

## Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | item `DONE`, **message supprimé** |
| Fichier S3 absent | item `FAILED` avec `error`, **message supprimé** (inutile de réessayer) |
| Message illisible (JSON invalide, champ obligatoire manquant) | log `WARNING`, **message non supprimé**, re-livré immédiatement → `jobs-dlq` après 3 réceptions |
| Erreur temporaire (Floci injoignable) | idem : re-livré, puis `jobs-dlq` après 3 réceptions |

Le worker ne doit **jamais** planter ; sur `SIGTERM`, il finit le message en cours et s'arrête (< 15 s).

## Métriques Prometheus

| Service | Cible | Métriques |
|---|---|---|
| API | `api:8000/metrics` | `uploads_total` (counter) · `http_requests_total{route,code}` (counter, `route` = gabarit Flask) · `upload_bytes` (histogram, 100 o → 10 Mo) |
| Worker | `worker:9100/metrics` | `jobs_processed_total` (counter) · `jobs_failed_total` (counter) · `job_processing_seconds` (histogram) |

> CI & Ops configure Prometheus (`api:8000`, `worker:9100` en compose ; `tasks.api` / `tasks.worker` en Swarm).

## Configuration commune

| Variable | Défaut | Utilisée par |
|---|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` (compose) | api, worker, init |
| `AWS_DEFAULT_REGION` | `us-east-1` | api, worker, init |
| `BUCKET_NAME` | `uploads` | api, worker, init |
| `QUEUE_NAME` | `jobs` (DLQ : `<QUEUE_NAME>-dlq`) | api, worker, init |
| `TABLE_NAME` | `results` | api, worker, init |
| `SECRETS_DIR` | `/run/secrets` | api, worker |
| `APP_VERSION` | `1.0.0` (build arg de l'image API) | api |
| `METRICS_PORT` | `9100` | worker |

**Secrets** :
- Docker secrets `aws_access_key_id` et `aws_secret_access_key` (Swarm uniquement), lus dans `/run/secrets/<nom>`.
- Repli sur `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (compose, tests) : la même image tourne partout.
- Avec Floci, n'importe quelle valeur est acceptée (`test`).
