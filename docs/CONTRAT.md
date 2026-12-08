# 📜 Contrat d'interface — v1

> Source de vérité partagée par l'API, le worker, la plateforme et la CI.
> À remplir **ensemble** en séquence 0, puis à valider dans l'issue « Contrat d'interface v1 »
> (template `📜 Contrat d'interface`). Toute modification ultérieure passe par une PR relue
> par les rôles concernés.
>
> Validé par : API ☐ · Worker ☐ · Plateforme ☐ · CI & Ops ☐

## Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` |
| Queue SQS | `jobs` |
| Dead-letter queue | `jobs-dlq`, `maxReceiveCount=3` (redrive policy posée par `init`) |
| Table DynamoDB | `results`, clé de partition `job_id` (S), `PAY_PER_REQUEST` |
| Clé S3 d'un fichier | `<job_id>/<nom_du_fichier>` (déjà utilisé par l'API) |

## Message SQS (JSON, publié par l'API)

```json
{
  "job_id": "3f2a…",
  "bucket": "uploads",
  "key": "3f2a…/rapport.pdf",
  "filename": "rapport.pdf",
  "submitted_at": "2026-01-01T00:00:00Z"
}
```

`job_id` et `key` sont **obligatoires** (le worker les exige). `bucket` vaut `BUCKET_NAME` si absent ;
`filename` vaut le dernier segment de `key` si absent. Champs inconnus : ignorés.

## Item DynamoDB (`results`)

| Attribut | Type | Écrit par | Remarque |
|---|---|---|---|
| `job_id` | S | API | clé de partition |
| `status` | S | API puis worker | `PENDING` (API, au dépôt) → `DONE` ou `FAILED` (worker) |
| `filename`, `submitted_at` | S | API | le worker ne les écrase jamais (`update_item`, pas `put_item`) ; `filename` est complété par le worker s'il manque |
| `lines`, `words`, `bytes` | N | worker | si `DONE` |
| `sha256` | S | worker | si `DONE` ; empreinte des octets bruts du fichier S3 (hex, 64 car.) |
| `processed_at` | S | worker | ISO 8601 UTC, posé à `DONE` et à `FAILED` |
| `error` | S | worker | si `FAILED` : raison lisible |

## API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | | |
| `GET /status/<job_id>` | | |
| `GET /healthz` | | |
| `GET /metrics` | | |

## Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | item `DONE` + stats, **puis** `delete_message` (supprimer en dernier : un crash entre les deux fait retraiter, jamais perdre) |
| Fichier S3 absent (`NoSuchKey`) | erreur **définitive** : item `FAILED` + `error`, message supprimé, `jobs_failed_total` +1 (inutile de réessayer) |
| Message illisible (JSON invalide, `job_id`/`key` manquant) | **retenté** (visibilité remise à 0) ; après 3 réceptions SQS l'envoie en `jobs-dlq`. Aucune écriture DynamoDB si `job_id` inconnu |
| Erreur passagère (S3/DynamoDB indisponible) | même chemin que ci-dessus ; à la 3ᵉ réception, l'item passe `FAILED` (« abandonné après N tentatives ») avant la DLQ, pour ne jamais rester `PENDING` |
| SQS/Floci injoignable | le worker ne plante pas : log + nouvel essai toutes les 2 s |
| SIGTERM | boucle arrêtée proprement ; les messages non commencés du lot sont rendus à la queue |

## Métriques Prometheus

| Service | Port | Métriques |
|---|---|---|
| API | 8000 (`/metrics`) | voir rôle API |
| Worker | 9100 (`/metrics`) | `jobs_processed_total` (Counter, jobs `DONE`), `jobs_failed_total` (Counter, jobs `FAILED` + tentatives en erreur), `job_processing_seconds` (Histogram, durée par message) |

## Configuration commune

| Variable | Défaut |
|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` |
| `AWS_DEFAULT_REGION` | `us-east-1` |
| `BUCKET_NAME` / `QUEUE_NAME` / `TABLE_NAME` | `uploads` / `jobs` / `results` |
| `METRICS_PORT` (worker) | `9100` |
| `MAX_RECEIVE_COUNT` (worker) | `3` — doit rester égal à la redrive policy de la queue |
| `SECRETS_DIR` | `/run/secrets` |

**Secrets** : `aws_access_key_id` et `aws_secret_access_key`, lus dans `/run/secrets/<nom>` ; si le fichier est absent, repli sur `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (compose). Jamais dans l'image ni dans les logs.
