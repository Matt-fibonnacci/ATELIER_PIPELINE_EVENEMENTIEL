# 📝 Rendu de l'équipe

> Chaque section est rédigée par le(s) titulaire(s) du rôle, **dans une PR relue par un autre
> membre**. Réponses courtes et précises : 3 à 6 lignes, avec une commande ou un extrait de
> code quand c'est utile. Le post-mortem est rédigé ensemble.

**Équipe** : … · **Dépôt** : … · **Release** : `v1.0.0`

---

## 1. Rôle API — @Tusvent

**Q1.** Pourquoi `POST /upload` renvoie-t-il `202 Accepted` et pas `200 OK` ? Que doit faire le client ensuite ?

> `202` signifie « demande acceptée, traitement pas encore fait » : l'API a seulement archivé le fichier et publié le job, l'analyse est faite plus tard par le worker. Répondre `200` laisserait croire que le résultat est prêt. Le client garde le `job_id` et interroge `GET /status/<job_id>` jusqu'à obtenir `DONE` ou `FAILED`.

**Q2.** Dans quel ordre l'API écrit-elle dans S3, DynamoDB et SQS ? Que se passerait-il si on envoyait le message SQS **avant** d'écrire `PENDING` ?

> S3 (`put_object`) → DynamoDB (`put_item` `PENDING`) → SQS (`send_message`). Le message est le déclencheur : tout ce dont le worker a besoin doit exister avant. Si SQS passait en premier, le worker pourrait écrire `DONE` puis l'API écraser l'item avec `PENDING` : le job resterait bloqué en `PENDING` pour toujours. Et si l'écriture DynamoDB échouait, un job fantôme serait traité sans trace côté API.

**Q3.** Comment l'API obtient-elle ses identifiants AWS en compose, puis en Swarm ? Pourquoi garder un « repli » sur les variables d'environnement ?

> `read_secret()` lit d'abord le fichier `/run/secrets/<nom>` (Docker secret, Swarm uniquement), sinon la variable d'environnement (`AWS_ACCESS_KEY_ID`… définies dans `compose.yml`). Le repli permet d'utiliser **la même image** en compose, en Swarm et dans les tests (moto), sans code spécifique à chaque environnement : les Docker secrets n'existent pas hors Swarm.

**Q4.** Comparez `docker history` de votre image avant / après le multi-stage. Qu'est-ce qui a disparu de l'image finale, et pourquoi la taille ne baisse-t-elle pas autant qu'espéré ?

> Avant : 1 282 Mo (base `python:3.12` complète + couche `pip install` de 79 Mo avec le cache). Après : 181 Mo (`docker history --human=false --format '{{.Size}}' <image>`). Ont disparu : le cache pip, pip lui-même, et toute la chaîne de compilation de l'image complète (gcc, en-têtes, outils Debian). Il reste la base slim (~135 Mo : Debian + Python) et le venv (48 Mo, dont 32 Mo pour `botocore`) : le multi-stage ne retire que ce qui sert au build, pas l'interpréteur ni les dépendances d'exécution.

## 2. Rôle Worker — @Wer0x

**Q1.** Que se passe-t-il si le worker plante **entre** `receive_message` et `delete_message` ? Le fichier est-il perdu ? Peut-il être traité deux fois ?

> Rien n'est perdu : `receive_message` ne supprime pas le message, il le rend seulement invisible
> pendant le *visibility timeout*. Sans `delete_message`, il réapparaît et un autre worker le
> reprend ; le fichier, lui, est toujours dans S3. Oui, il peut être traité deux fois (SQS
> garantit « au moins une fois ») : c'est sans danger car le traitement est **idempotent**
> (`put_item` du même `job_id` avec le même SHA-256 écrase le même résultat).

**Q2.** Quelle différence faites-vous entre une erreur « définitive » (→ `FAILED`) et une erreur « passagère » (→ retry puis DLQ) ? Donnez un exemple de chaque.

> Définitive : réessayer ne changera rien, par ex. `NoSuchKey` (fichier absent de S3) → item
> `FAILED` avec `error`, message supprimé. Passagère ou inconnue : Floci qui redémarre
> (timeout de connexion), ou un message JSON illisible → `change_message_visibility(0)`, le
> message est re-livré ; après `maxReceiveCount=3`, la redrive policy le place en DLQ pour examen.

**Q3.** Pourquoi un long polling (`WaitTimeSeconds=10`) plutôt qu'une boucle `receive_message` + `sleep(1)` ?

> Le long polling garde la requête ouverte jusqu'à 10 s et répond **dès** qu'un message
> arrive : pas de latence ajoutée (jusqu'à 1 s avec `sleep(1)`) et ~10 fois moins d'appels à
> vide quand la queue est calme (sur AWS, chaque appel est facturé). Il interroge aussi tous
> les serveurs SQS, donc moins de réponses vides « à tort ».

**Q4.** Avec 2 replicas du worker en Swarm, comment SQS évite-t-il qu'un même message soit traité par les deux en même temps ? Montrez-le avec une requête PromQL.

> Quand un replica reçoit un message, SQS le rend **invisible** aux autres consommateurs
> pendant le visibility timeout : les deux replicas reçoivent des messages différents.
> `sum by (instance) (rate(jobs_processed_total[1m]))` montre deux courbes qui se partagent la
> charge pendant `load.sh`, et `sum(increase(jobs_processed_total[10m]))` est égal au nombre
> de dépôts (pas de double comptage).

## 3. Rôle Plateforme — @…

**Q1.** Pourquoi le worker n'est-il **pas** sur le réseau `front` ? Quel risque concret cela évite-t-il ?

> …

**Q2.** Named volume ou bind mount : lequel avez-vous utilisé pour quoi, et pourquoi ?

> …

**Q3.** Pourquoi `docker stack deploy` a-t-il besoin d'une registry, alors que `docker compose` non ?

> …

**Q4.** Les Docker secrets n'existent qu'en mode Swarm. Où se trouve le secret dans le conteneur, et en quoi est-ce mieux qu'une variable d'environnement ?

> …

## 4. Rôle CI & Ops — @ZOMephisto

**Q1.** Pourquoi scanner l'image **avant** de la pousser sur GHCR, et pas après ?

> Une image vulnérable ne doit jamais être publiée : une fois sur GHCR elle peut être tirée par n'importe qui (ou par Swarm) avant qu'on s'en aperçoive, et la retirer ne rattrape pas les pulls déjà faits. Scanner avant le `push` fait de Trivy une barrière (exit-code 1 sur CRITICAL) : le registre ne contient que des images validées.

**Q2.** Pourquoi la protection de `main` exige-t-elle le job `ci-ok` plutôt que directement `e2e` ? (Indice : que vaut un job *sauté* pour GitHub ?)

> Un job *sauté* (`skipped`, ex. `push` hors `main`, ou `e2e` quand `build` échoue) est considéré comme « réussi » par la protection de branche si on l'exige directement : un échec en amont pourrait donc laisser passer la PR. `ci-ok` tourne en `if: always()`, lit le `result` de chaque job requis et échoue si l'un est `failure`/`cancelled` (ou `skipped` de façon inattendue) ; c'est un unique check stable à exiger.

**Q3.** Pourquoi Prometheus utilise-t-il `tasks.api` en Swarm et pas `api` ?

> En Swarm, `api` résout vers la VIP du service : un load-balancer qui répartit les connexions sur les replicas, donc Prometheus ne scraperait qu'un replica à tour de rôle. `tasks.api` renvoie un enregistrement A par tâche (IP de chaque replica) : `dns_sd_configs` crée une cible par replica et chaque instance est mesurée.

**Q4.** Collez une capture (ou la requête PromQL) du panel Grafana le plus utile pendant `./scripts/load.sh`, et expliquez ce qu'il montre.

> Panel « Jobs traites et echoues par seconde » : `sum(rate(jobs_processed_total[1m]))` et `sum(rate(jobs_failed_total[1m]))`. Pendant `load.sh`, on voit si le worker suit le débit d'uploads (`sum(rate(uploads_total[1m]))`) : un écart croissant = file SQS qui s'accumule ; jobs_failed > 0 = erreurs de traitement. Complété par le p95 `histogram_quantile(0.95, sum by (le) (rate(job_processing_seconds_bucket[5m])))`.

## 5. Questions d'équipe

**E1.** Décrivez le rolling update de l'API (version affichée par `/healthz` avant/après) et le rollback sur l'image cassée : commandes, durée, y a-t-il eu une coupure ?

> …

**E2.** Quelle modification du contrat (`docs/CONTRAT.md`) avez-vous dû négocier entre rôles ? Lien vers l'issue ou la PR.

> …

**E3.** Quelle review vous a fait trouver un vrai problème ? Lien vers le commentaire.

> …

**E4.** Si vous deviez passer de 1 à 3 nœuds Swarm, que faudrait-il changer (registry, volumes, Floci…) ?

> …

## 6. Post-mortem d'incident (séquence 4)

| | |
|---|---|
| Issue | #… |
| PR de correction | #… |
| Détecté à / résolu à | … / … |

**Résumé** (2 lignes, compréhensible par un non-technicien) :

> …

**Chronologie** :

| Heure | Événement |
|---|---|
| | |

**Cause racine** (les « 5 pourquoi ») :

> …

**Ce qui a bien marché / ce qui a mal marché** :

> …

**Actions pour que ça ne se reproduise pas** (avec un responsable chacune) :

- [ ] …
