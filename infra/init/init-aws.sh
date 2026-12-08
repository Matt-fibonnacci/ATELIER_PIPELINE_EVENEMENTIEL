#!/usr/bin/env bash
# Crée les ressources AWS du contrat dans Floci. IDEMPOTENT : peut être relancé sans erreur.
# Exécuté par le service `init` (image amazon/aws-cli) avec AWS_ENDPOINT_URL=http://floci:4566.
set -euo pipefail

BUCKET_NAME="${BUCKET_NAME:-uploads}"
QUEUE_NAME="${QUEUE_NAME:-jobs}"
DLQ_NAME="${QUEUE_NAME}-dlq"
TABLE_NAME="${TABLE_NAME:-results}"

# En mode Swarm, les identifiants arrivent par Docker secrets (comme pour l'API et le worker)
[ -f /run/secrets/aws_access_key_id ] && AWS_ACCESS_KEY_ID="$(cat /run/secrets/aws_access_key_id)"
[ -f /run/secrets/aws_secret_access_key ] && AWS_SECRET_ACCESS_KEY="$(cat /run/secrets/aws_secret_access_key)"
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_PAGER=""

echo "==> Attente de Floci sur ${AWS_ENDPOINT_URL}"
for _ in $(seq 1 30); do
  aws s3api list-buckets >/dev/null 2>&1 && break
  sleep 2
done

aws s3api head-bucket --bucket "$BUCKET_NAME" 2>/dev/null || aws s3api create-bucket --bucket "$BUCKET_NAME"
# Si le bucket existe déjà rien ne se passe. Si non le bucket est créé.

DLQ_URL=$(aws sqs get-queue-url --queue-name "$DLQ_NAME" --query QueueUrl --output text 2>/dev/null || aws sqs create-queue --queue-name "$DLQ_NAME" --query QueueUrl --output text)
# Récupère l'URL de la DLQ si elle existe et la créer si non.
DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" --attribute-names QueueArn --query Attributes.QueueArn --output text)
# Récupère l'ARN de la DLQ
echo "==> DLQ ${DLQ_NAME} : ${DLQ_ARN}"
QUEUE_URL=$(aws sqs get-queue-url --queue-name "$QUEUE_NAME" --query QueueUrl --output text 2>/dev/null || aws sqs create-queue --queue-name "$QUEUE_NAME" --query QueueUrl --output text)
# Vérifie si la queue principale existe, si non il la créée
cat > /tmp/redrive.json <<EOF
{"RedrivePolicy": "{\"deadLetterTargetArn\":\"${DLQ_ARN}\",\"maxReceiveCount\":\"3\"}"}
EOF
aws sqs set-queue-attributes --queue-url "$QUEUE_URL" --attributes file:///tmp/redrive.json
# Écrit la RedrivePolicy et l'applique à la queue principale
echo "==> Queue ${QUEUE_NAME} : RedrivePolicy -> ${DLQ_NAME} (maxReceiveCount=3)"

if aws dynamodb describe-table --table-name "$TABLE_NAME" >/dev/null 2>&1; then
  echo "==> Table ${TABLE_NAME} déjà présente"
else
  echo "==> Création de la table ${TABLE_NAME}"
  aws dynamodb create-table --table-name "$TABLE_NAME" --attribute-definitions AttributeName=job_id,AttributeType=S --key-schema AttributeName=job_id,KeyType=HASH --billing-mode PAY_PER_REQUEST >/dev/null
fi
aws dynamodb wait table-exists --table-name "$TABLE_NAME"

echo "==> Init terminée"
