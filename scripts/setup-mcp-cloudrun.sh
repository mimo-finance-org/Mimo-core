#!/usr/bin/env bash
# ==============================================================================
# Configure le serveur MCP lecture seule (/mcp) sur Cloud Run via Secret Manager
# ==============================================================================
# Usage:
#   ./scripts/setup-mcp-cloudrun.sh <TON_EMAIL_MIMO>
#
# Ce script :
#   1. Génère un Bearer token aléatoire cryptographiquement sûr (48 caractères)
#   2. Le stocke dans GCP Secret Manager sous le nom `mcp-api-token`
#   3. Donne l'accès Secret Manager au Service Account de Cloud Run
#   4. Configure `MCP_API_TOKEN` (via Secret Manager) et `MCP_USER_EMAIL` sur `mimo-backend`
#   5. Affiche l'URL MCP et le prompt prêt à coller dans Meta Muse (ne stocke le token nulle part sur disque)
# ==============================================================================
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-project-df0355fd-eba9-4724-bbd}"
REGION="${GCP_REGION:-europe-west1}"
SERVICE_NAME="${BACKEND_SERVICE:-mimo-backend}"
SECRET_NAME="mcp-api-token"

if [ $# -lt 1 ] || [ -z "${1:-}" ]; then
  echo "Usage: $0 <email-du-compte-mimo>"
  exit 1
fi

MCP_USER_EMAIL="$1"

echo "🔐 Génération d'un Bearer token MCP aléatoire..."
MCP_TOKEN="mimo_mcp_$(openssl rand -hex 24)"

if gcloud secrets describe "$SECRET_NAME" --project="$PROJECT_ID" >/dev/null 2>&1; then
  echo "📦 Ajout d'une nouvelle version au secret Secret Manager '$SECRET_NAME'..."
  printf '%s' "$MCP_TOKEN" | gcloud secrets versions add "$SECRET_NAME" \
    --project="$PROJECT_ID" \
    --data-file=- >/dev/null
else
  echo "📦 Création du secret Secret Manager '$SECRET_NAME'..."
  printf '%s' "$MCP_TOKEN" | gcloud secrets create "$SECRET_NAME" \
    --project="$PROJECT_ID" \
    --replication-policy="automatic" \
    --data-file=- >/dev/null
fi

CLOUD_RUN_SA=$(gcloud run services describe "$SERVICE_NAME" \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --format='value(spec.template.spec.serviceAccountName)')

if [ -n "$CLOUD_RUN_SA" ]; then
  echo "🔑 Vérification du droit secretAccessor pour $CLOUD_RUN_SA..."
  gcloud secrets add-iam-policy-binding "$SECRET_NAME" \
    --project="$PROJECT_ID" \
    --member="serviceAccount:${CLOUD_RUN_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --quiet >/dev/null
fi

echo "🚀 Mise à jour de Cloud Run ($SERVICE_NAME)..."
gcloud run services update "$SERVICE_NAME" \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --update-secrets="MCP_API_TOKEN=${SECRET_NAME}:latest" \
  --update-env-vars="MCP_USER_EMAIL=${MCP_USER_EMAIL}" \
  --quiet >/dev/null

BACKEND_URL=$(gcloud run services describe "$SERVICE_NAME" \
  --region="$REGION" \
  --project="$PROJECT_ID" \
  --format='value(status.url)')

echo ""
echo "======================================================================"
echo " ✅ Serveur MCP lecture seule prêt sur Cloud Run !"
echo "======================================================================"
echo " URL MCP      : ${BACKEND_URL}/mcp"
echo " Compte ciblé : ${MCP_USER_EMAIL}"
echo " Bearer Token : ${MCP_TOKEN}"
echo " (À saisir UNIQUEMENT dans la fenêtre sécurisée de Muse, jamais dans le chat !)"
echo "======================================================================"
echo ""
echo "Prompt à envoyer à Muse :"
echo "  Crée un connecteur personnalisé vers ce serveur MCP : ${BACKEND_URL}/mcp"
echo "  Authentification par bearer token. Commence par lister les outils."
echo ""
echo "Règle à lui donner ensuite :"
echo "  Pour toute question d'argent, utilise les outils Mimo, ne calcule jamais"
echo "  toi-même les soldes ou projections et cite les chiffres exacts reçus."
echo "======================================================================"
