# 🧯 Dépannage

Commencez toujours par : `docker compose ps -a` puis `docker compose logs <service> --tail 50`.

## Codespaces

| Symptôme | Cause probable | Solution |
|---|---|---|
| Une URL `*.app.github.dev` renvoie 401/404 | port privé ou pas encore transféré | onglet **PORTS** → clic droit → *Port Visibility* ; ou rouvrir l'URL depuis l'onglet |
| `docker: Cannot connect to the Docker daemon` | docker-in-docker pas encore démarré | attendre 30 s ; sinon *Rebuild Container* |
| Le Codespace est très lent / builds interminables | machine 2 cœurs, toute la stack + Swarm | `docker compose down` avant `swarm-up.sh` ; préférer une machine 4 cœurs |
| « Quota Codespaces épuisé » | Codespaces laissés allumés | [github.com/codespaces](https://github.com/codespaces) → *Stop codespace* en fin de séance |
| `check.sh` met longtemps la première fois | création du venv pytest dans `~/.cache` | normal, une seule fois |

## Floci / AWS

| Symptôme | Cause probable | Solution |
|---|---|---|
| Le worker reçoit `QueueUrl=http://localhost:4566/...` et n'arrive pas à lire la queue | `FLOCI_HOSTNAME` absent | `FLOCI_HOSTNAME: floci` dans le service floci |
| `NoCredentialsError` dans l'API ou le worker | ni secret ni variable d'env | compose : `AWS_ACCESS_KEY_ID=test` ; Swarm : `docker secret ls`, et le **nom** du secret = celui lu par le code |
| `QueueDoesNotExist` / `NoSuchBucket` | le service `init` a échoué | `docker compose logs init` ; relancer `docker compose run --rm init` |
| `init` exit 254 sur `create-queue` | `create-queue` avec des attributs différents d'une queue existante | appliquer les attributs avec `set-queue-attributes` (idempotent) |
| Les données disparaissent après `down` | mode mémoire ou `down -v` | `FLOCI_STORAGE_MODE=persistent` + volume `floci-data` ; ne pas utiliser `-v` |
| Utiliser l'AWS CLI depuis le terminal | — | `aws --endpoint-url http://localhost:4566 sqs list-queues` (variables déjà définies dans le Codespace) |

## Images & sécurité

| Symptôme | Cause probable | Solution |
|---|---|---|
| `PermissionError` au démarrage (read-only file system) | l'appli écrit hors de `/tmp` | écrire dans `/tmp` (tmpfs) uniquement |
| gunicorn : `No usable temporary directory found` | `read_only: true` sans tmpfs `/tmp` | compose : `tmpfs: [/tmp]` ; **Swarm : `tmpfs:` est ignoré**, utiliser `volumes: - {type: tmpfs, target: /tmp}` |
| Healthcheck `unhealthy` alors que l'appli marche | `curl` absent de l'image slim | healthcheck en Python (`urllib.request`) |
| Trivy rouge en CI | CVE CRITICAL corrigée dans une version plus récente de la base | mettre à jour le tag de l'image de base (épinglé !) |
| hadolint DL3008/DL3013 | paquets non épinglés | épingler, ou justifier avec `# hadolint ignore=…` |

## Swarm

| Symptôme | Cause probable | Solution |
|---|---|---|
| `could not choose an IP address to advertise` | plusieurs interfaces réseau | `docker swarm init --advertise-addr 127.0.0.1` (fait par `swarm-up.sh`) |
| `No such image: localhost:5000/...` | image pas poussée dans la registry locale | `docker compose build && docker compose push` (fait par `swarm-up.sh`) |
| `failed to update config ...: only updates to Labels are allowed` | un `config` Swarm est immuable | `swarm-up.sh` nomme les configs avec un hash du contenu (`CFG_HASH`) |
| `secret not found: aws_access_key_id` | secrets non créés | `docker secret ls` ; relancer `swarm-up.sh` |
| `bind: address already in use` sur 8000/3000/9090 | la stack compose tourne encore | `docker compose down` (fait par `swarm-up.sh`) |
| Service bloqué en `0/2`, tâches `Failed` | voir l'erreur exacte | `docker service ps --no-trunc pipeline_api` puis `docker service logs pipeline_api` |
| Service à `0/2`, tâches `Complete` (pas `Failed`), jamais relancées | conteneur tué car *unhealthy*, sorti en code 0, avec `restart_policy: on-failure` | `restart_policy: {condition: any}` pour les services longue durée |
| Portainer : « timed out for security purposes » | compte admin non créé dans les 5 min | `docker service update --force pipeline_portainer` |
| Le rolling update ne revient pas en arrière | `failure_action` absent ou `monitor` trop court | `update_config: {failure_action: rollback, monitor: 30s}` |

## CI GitHub Actions

| Symptôme | Cause probable | Solution |
|---|---|---|
| `pr-hygiene` rouge : commits non conformes | message hors convention | `git rebase -i origin/main` → `reword` → `git push --force-with-lease` |
| `pr-hygiene` rouge : `Closes #` absent | description de PR | éditer la description, le job se relance |
| Upload SARIF en échec | code scanning désactivé (dépôt privé) | dépôt public, ou ignorer (l'étape est `continue-on-error`) |
| Push GHCR `denied` | permissions du token | `permissions: packages: write` sur le job, et *Settings → Actions → Workflow permissions* |
| e2e rouge en CI mais vert en local | ordre de démarrage, timeout | lire l'étape « Logs en cas d'échec » ; `--wait-timeout` |

## Commandes utiles

```bash
docker compose ps -a                         # état + healthchecks
docker compose logs -f worker                # suivre les logs
docker compose run --rm init                 # rejouer l'init (idempotent)
aws --endpoint-url http://localhost:4566 sqs get-queue-attributes \
  --queue-url http://localhost:4566/000000000000/jobs-dlq --attribute-names All
docker inspect --format '{{json .NetworkSettings.Networks}}' pipeline-worker-1
docker stack services pipeline && docker service ps pipeline_api --no-trunc
```
