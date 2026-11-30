#!/usr/bin/env bash
# Call the deployed function once with your own gcloud identity.
#   bigpond/scripts/invoke.sh '{"mode":"weekly"}'
#   bigpond/scripts/invoke.sh '{"mode":"find_earliest","since":"2020-01-01"}'
# Prints the JSON response; exits non-zero unless HTTP 200.
set -euo pipefail
PROJECT="${PROJECT:-ga4-on3-media}"
REGION="${REGION:-us-central1}"
FUNCTION="${FUNCTION:-bigpond-loader}"
BODY="${1:?usage: invoke.sh '<json body>'}"

URL="$(gcloud functions describe "$FUNCTION" --gen2 --project "$PROJECT" --region "$REGION" --format='value(serviceConfig.uri)')"
OUT="$(curl -sS --max-time 3700 -w '\n%{http_code}' -X POST "$URL" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H "Content-Type: application/json" --data "$BODY")"
CODE="${OUT##*$'\n'}"
echo "${OUT%$'\n'*}"
[ "$CODE" = "200" ] || { echo "HTTP ${CODE}" >&2; exit 1; }
