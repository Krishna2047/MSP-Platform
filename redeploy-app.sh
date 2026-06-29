#!/bin/bash
set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

REGION=""
DEPLOY_BACKEND=true
DEPLOY_FRONTEND=true
SKIP_INVALIDATION=false

usage() {
  cat <<EOF
Usage: ./redeploy-app.sh [--region ap-northeast-2] [--backend-only | --frontend-only] [--skip-invalidation]

Rebuilds and redeploys only the application layers:
  - Backend: Docker build -> ECR push -> ECS force new deployment
  - Frontend: Vite build with current Cognito/API outputs -> S3 sync -> CloudFront invalidation

Examples:
  ./redeploy-app.sh
  ./redeploy-app.sh --backend-only
  ./redeploy-app.sh --frontend-only --region ap-northeast-2
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --region)
      REGION="$2"
      shift 2
      ;;
    --backend-only)
      DEPLOY_BACKEND=true
      DEPLOY_FRONTEND=false
      shift
      ;;
    --frontend-only)
      DEPLOY_BACKEND=false
      DEPLOY_FRONTEND=true
      shift
      ;;
    --skip-invalidation)
      SKIP_INVALIDATION=true
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo -e "${RED}Unknown option: $1${NC}"
      usage
      exit 1
      ;;
  esac
done

require_file() {
  local file_path="$1"
  if [ ! -f "$file_path" ]; then
    echo -e "${RED}Required file not found: $file_path${NC}"
    exit 1
  fi
}

require_cmd() {
  local cmd="$1"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo -e "${RED}Required command not found: $cmd${NC}"
    exit 1
  fi
}

run_frontend_npm() {
  if command -v npm >/dev/null 2>&1; then
    npm "$@"
    return
  fi
  if command -v npm.cmd >/dev/null 2>&1; then
    npm.cmd "$@"
    return
  fi
  echo -e "${RED}npm is not installed or not available in PATH${NC}"
  exit 1
}

resolve_frontend_npm_cmd() {
  if command -v npm >/dev/null 2>&1; then
    command -v npm
    return
  fi
  if command -v npm.cmd >/dev/null 2>&1; then
    command -v npm.cmd
    return
  fi
  echo -e "${RED}npm is not installed or not available in PATH${NC}" >&2
  exit 1
}

require_file "infrastructure/cdk/outputs.json"
require_file "backend/.env"
require_file "backend/Dockerfile"
require_cmd aws
require_cmd jq
require_cmd docker

stack_exists() {
  local stack_name="$1"
  aws cloudformation describe-stacks \
    --stack-name "$stack_name" \
    --region "$REGION" \
    --query 'Stacks[0].StackName' \
    --output text >/dev/null 2>&1
}

get_stack_output() {
  local stack_name="$1"
  local output_key="$2"
  aws cloudformation describe-stacks \
    --stack-name "$stack_name" \
    --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey=='${output_key}'].OutputValue | [0]" \
    --output text 2>/dev/null | tr -d '\r'
}

if [ -z "$REGION" ]; then
  REGION=$(aws configure get region 2>/dev/null || true)
fi

if [ -z "$REGION" ] || [ "$REGION" = "None" ]; then
  REGION="ap-northeast-2"
fi

set -a
. backend/.env
set +a

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text --region "$REGION")"
CURRENT_ARN="$(aws sts get-caller-identity --query Arn --output text --region "$REGION")"

API_URL="$(jq -r '.MSPAssistantBackendStack.APIURL // empty' infrastructure/cdk/outputs.json | sed 's|/$||')"
ECR_REPO_URI="$(jq -r '.MSPAssistantBackendStack.ECRRepositoryUri // empty' infrastructure/cdk/outputs.json)"
ECS_CLUSTER="$(jq -r '.MSPAssistantBackendStack.ECSClusterName // empty' infrastructure/cdk/outputs.json)"
ECS_SERVICE="$(jq -r '.MSPAssistantBackendStack.ECSServiceName // empty' infrastructure/cdk/outputs.json)"
S3_BUCKET="$(jq -r '.MSPAssistantFrontendStack.S3BucketName // empty' infrastructure/cdk/outputs.json)"
FRONTEND_URL="$(jq -r '.MSPAssistantFrontendStack.FrontendURL // empty' infrastructure/cdk/outputs.json)"
USER_POOL_ID="$(jq -r '.MSPAssistantBackendStack.CognitoUserPoolId // empty' infrastructure/cdk/outputs.json)"
CLIENT_ID="$(jq -r '.MSPAssistantBackendStack.CognitoWebClientId // empty' infrastructure/cdk/outputs.json)"
ALB_ENDPOINT="$(jq -r '.MSPAssistantBackendStack.ALBEndpoint // empty' infrastructure/cdk/outputs.json)"

if [ -z "$API_URL" ] || [ "$API_URL" = "None" ]; then
  API_URL="$(get_stack_output MSPAssistantBackendStack APIURL || true)"
  API_URL="${API_URL%/}"
fi
if [ -z "$ECR_REPO_URI" ] || [ "$ECR_REPO_URI" = "None" ]; then
  ECR_REPO_URI="$(get_stack_output MSPAssistantBackendStack ECRRepositoryUri || true)"
fi
if [ -z "$ECS_CLUSTER" ] || [ "$ECS_CLUSTER" = "None" ]; then
  ECS_CLUSTER="$(get_stack_output MSPAssistantBackendStack ECSClusterName || true)"
fi
if [ -z "$ECS_SERVICE" ] || [ "$ECS_SERVICE" = "None" ]; then
  ECS_SERVICE="$(get_stack_output MSPAssistantBackendStack ECSServiceName || true)"
fi
if [ -z "$USER_POOL_ID" ] || [ "$USER_POOL_ID" = "None" ]; then
  USER_POOL_ID="$(get_stack_output MSPAssistantBackendStack CognitoUserPoolId || true)"
fi
if [ -z "$CLIENT_ID" ] || [ "$CLIENT_ID" = "None" ]; then
  CLIENT_ID="$(get_stack_output MSPAssistantBackendStack CognitoWebClientId || true)"
fi
if [ -z "$ALB_ENDPOINT" ] || [ "$ALB_ENDPOINT" = "None" ]; then
  ALB_ENDPOINT="$(get_stack_output MSPAssistantBackendStack ALBEndpoint || true)"
fi

if stack_exists MSPAssistantFrontendStack; then
  if [ -z "$S3_BUCKET" ] || [ "$S3_BUCKET" = "None" ]; then
    S3_BUCKET="$(get_stack_output MSPAssistantFrontendStack S3BucketName || true)"
  fi
  if [ -z "$FRONTEND_URL" ] || [ "$FRONTEND_URL" = "None" ]; then
    FRONTEND_URL="$(get_stack_output MSPAssistantFrontendStack FrontendURL || true)"
  fi
fi

if [ -z "$API_URL" ] || [ -z "$ECR_REPO_URI" ] || [ -z "$ECS_CLUSTER" ] || [ -z "$ECS_SERVICE" ]; then
  echo -e "${RED}Missing backend deployment outputs in infrastructure/cdk/outputs.json${NC}"
  exit 1
fi

if [ "$DEPLOY_FRONTEND" = true ] && { [ -z "$S3_BUCKET" ] || [ -z "$FRONTEND_URL" ] || [ -z "$USER_POOL_ID" ] || [ -z "$CLIENT_ID" ]; }; then
  echo -e "${RED}Missing frontend deployment outputs. Neither infrastructure/cdk/outputs.json nor CloudFormation provided complete MSPAssistantFrontendStack values.${NC}"
  echo "Required values:"
  echo "  S3 bucket:    ${S3_BUCKET:-missing}"
  echo "  Frontend URL: ${FRONTEND_URL:-missing}"
  echo "  User pool id: ${USER_POOL_ID:-missing}"
  echo "  Client id:    ${CLIENT_ID:-missing}"
  echo ""
  echo "If the frontend stack has not been deployed yet, run:"
  echo "  cd infrastructure/cdk"
  echo "  cdk deploy MSPAssistantFrontendStack --require-approval never --outputs-file outputs.json"
  exit 1
fi

API_GATEWAY_ID="$(echo "$API_URL" | sed 's|https://||' | cut -d'.' -f1)"
CLOUDFRONT_DOMAIN="$(echo "$FRONTEND_URL" | sed 's|https://||')"
STREAM_BASE_URL=""
if [ -n "$FRONTEND_URL" ]; then
  STREAM_BASE_URL="${FRONTEND_URL}/api/v1"
fi

echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}  MSP Assistant App Redeploy${NC}"
echo -e "${GREEN}========================================${NC}"
echo "Account: $ACCOUNT_ID"
echo "Caller:  $CURRENT_ARN"
echo "Region:  $REGION"
echo "API:     $API_URL"
echo "Frontend:$FRONTEND_URL"
echo "Backend: $ECS_CLUSTER / $ECS_SERVICE"
echo ""

deploy_backend() {
  local image_tag="app-$(date +%Y%m%d-%H%M%S)"
  local ecr_registry="${ACCOUNT_ID}.dkr.ecr.${REGION}.amazonaws.com"
  local repository_name
  repository_name="$(basename "$ECR_REPO_URI")"

  echo -e "${YELLOW}[Backend] Building backend container...${NC}"
  docker build --platform linux/amd64 --no-cache -t msp-assistant-backend:latest -f backend/Dockerfile .
  docker tag msp-assistant-backend:latest "${ECR_REPO_URI}:latest"
  docker tag msp-assistant-backend:latest "${ECR_REPO_URI}:${image_tag}"

  echo -e "${YELLOW}[Backend] Logging into ECR...${NC}"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$ecr_registry"

  echo -e "${YELLOW}[Backend] Pushing images...${NC}"
  docker push "${ECR_REPO_URI}:latest"
  docker push "${ECR_REPO_URI}:${image_tag}"

  echo -e "${YELLOW}[Backend] Forcing ECS deployment...${NC}"
  aws ecs update-service \
    --cluster "$ECS_CLUSTER" \
    --service "$ECS_SERVICE" \
    --force-new-deployment \
    --region "$REGION" >/dev/null

  echo -e "${YELLOW}[Backend] Waiting for ECS to stabilize...${NC}"
  aws ecs wait services-stable \
    --cluster "$ECS_CLUSTER" \
    --services "$ECS_SERVICE" \
    --region "$REGION"

  local image_digest
  image_digest="$(aws ecr describe-images \
    --repository-name "$repository_name" \
    --image-ids imageTag="${image_tag}" \
    --region "$REGION" \
    --query 'imageDetails[0].imageDigest' \
    --output text 2>/dev/null || true)"

  echo -e "${GREEN}[Backend] Deploy complete${NC}"
  echo "  Image tag:    ${image_tag}"
  echo "  Image digest: ${image_digest:-unavailable}"
  echo "  ECS service:  ${ECS_SERVICE}"
}

find_distribution_id() {
  aws cloudfront list-distributions \
    --query "DistributionList.Items[?DomainName=='${CLOUDFRONT_DOMAIN}'].Id | [0]" \
    --output text 2>/dev/null
}

sync_gateway_cors() {
  if [ -z "$FRONTEND_URL" ] || [ -z "$API_GATEWAY_ID" ]; then
    return
  fi

  echo -e "${YELLOW}[Frontend] Verifying API Gateway CORS for CloudFront...${NC}"

  for resp_type in UNAUTHORIZED ACCESS_DENIED DEFAULT_4XX DEFAULT_5XX REQUEST_TOO_LARGE; do
    aws apigateway update-gateway-response \
      --rest-api-id "$API_GATEWAY_ID" \
      --response-type "$resp_type" \
      --patch-operations "[{\"op\":\"replace\",\"path\":\"/responseParameters/gatewayresponse.header.Access-Control-Allow-Origin\",\"value\":\"'$FRONTEND_URL'\"},{\"op\":\"replace\",\"path\":\"/responseParameters/gatewayresponse.header.Access-Control-Allow-Headers\",\"value\":\"'Content-Type,Authorization,X-Amzn-Trace-Id,Cache-Control,X-Workspace-Account'\"}]" \
      --region "$REGION" >/dev/null 2>&1 || true
  done

  local resources
  resources="$(aws apigateway get-resources --rest-api-id "$API_GATEWAY_ID" --output json --region "$REGION")"
  local resources_with_options
  resources_with_options="$(echo "$resources" | jq -r '.items[] | select(.resourceMethods.OPTIONS != null) | .id')"

  for resource_id in $resources_with_options; do
    local integration
    integration="$(aws apigateway get-integration \
      --rest-api-id "$API_GATEWAY_ID" \
      --resource-id "$resource_id" \
      --http-method OPTIONS \
      --region "$REGION" 2>/dev/null || true)"

    if [ -z "$integration" ]; then
      continue
    fi

    local status_codes
    status_codes="$(echo "$integration" | jq -r '.integrationResponses | keys[]' 2>/dev/null || true)"
    for status_code in $status_codes; do
      local patch_json
      patch_json="$(jq -cn \
        --arg origin "'$FRONTEND_URL'" \
        --arg headers "'Content-Type,Authorization,X-Amzn-Trace-Id,Cache-Control,X-Workspace-Account'" \
        '[{"op":"replace","path":"/responseParameters/method.response.header.Access-Control-Allow-Origin","value":$origin},{"op":"replace","path":"/responseParameters/method.response.header.Access-Control-Allow-Headers","value":$headers}]')"
      aws apigateway update-integration-response \
        --rest-api-id "$API_GATEWAY_ID" \
        --resource-id "$resource_id" \
        --http-method OPTIONS \
        --status-code "$status_code" \
        --patch-operations "$patch_json" \
        --region "$REGION" >/dev/null 2>&1 || true
    done
  done

  aws apigateway create-deployment \
    --rest-api-id "$API_GATEWAY_ID" \
    --stage-name prod \
    --description "App-only redeploy CORS refresh" \
    --region "$REGION" >/dev/null 2>&1 || true
}

deploy_frontend() {
  local frontend_npm_cmd
  frontend_npm_cmd="$(resolve_frontend_npm_cmd)"

  echo -e "${YELLOW}[Frontend] Writing frontend/.env from live stack outputs...${NC}"
  cat > frontend/.env <<EOF
# Auto-generated by redeploy-app.sh
VITE_AWS_REGION=$REGION
VITE_COGNITO_USER_POOL_ID=$USER_POOL_ID
VITE_COGNITO_CLIENT_ID=$CLIENT_ID
VITE_API_BASE_URL=${API_URL}/api/v1
VITE_WS_URL=wss://$(echo "$API_URL" | sed 's|https://||')/api/v1/ws
VITE_STREAM_BASE_URL=${STREAM_BASE_URL}
EOF

  echo -e "${YELLOW}[Frontend] Updating backend/.env CORS hints...${NC}"
  if grep -q "^FRONTEND_URL=" backend/.env 2>/dev/null; then
    sed -i "s|^FRONTEND_URL=.*|FRONTEND_URL=$FRONTEND_URL|" backend/.env
  else
    echo "FRONTEND_URL=$FRONTEND_URL" >> backend/.env
  fi
  if grep -q "^CLOUDFRONT_DOMAIN=" backend/.env 2>/dev/null; then
    sed -i "s|^CLOUDFRONT_DOMAIN=.*|CLOUDFRONT_DOMAIN=$CLOUDFRONT_DOMAIN|" backend/.env
  else
    echo "CLOUDFRONT_DOMAIN=$CLOUDFRONT_DOMAIN" >> backend/.env
  fi

  echo -e "${YELLOW}[Frontend] Updating Content Security Policy for direct S3 uploads...${NC}"
  local csp_content
  csp_content="default-src 'self' https://cognito-idp.${REGION}.amazonaws.com https://cognito-identity.${REGION}.amazonaws.com https://sts.${REGION}.amazonaws.com; script-src 'self'; style-src 'self'; connect-src 'self' https://cognito-idp.${REGION}.amazonaws.com https://cognito-identity.${REGION}.amazonaws.com https://sts.${REGION}.amazonaws.com https://*.execute-api.${REGION}.amazonaws.com https://*.s3.amazonaws.com https://*.s3.${REGION}.amazonaws.com wss://*.execute-api.${REGION}.amazonaws.com; font-src 'self' data:; img-src 'self' data: https:;"
  if grep -q "Content-Security-Policy" frontend/index.html; then
    sed -i "s|<meta http-equiv=\"Content-Security-Policy\".*>|<meta http-equiv=\"Content-Security-Policy\" content=\"$csp_content\">|" frontend/index.html
  else
    sed -i "/<meta name=\"viewport\"/a\    <meta http-equiv=\"Content-Security-Policy\" content=\"$csp_content\">" frontend/index.html
  fi

  echo -e "${YELLOW}[Frontend] Installing dependencies...${NC}"
  (
    cd frontend
    "$frontend_npm_cmd" install
    echo -e "${YELLOW}[Frontend] Building production bundle...${NC}"
    "$frontend_npm_cmd" run build
  )

  echo -e "${YELLOW}[Frontend] Syncing dist to S3...${NC}"
  aws s3 sync frontend/dist/ "s3://${S3_BUCKET}" --delete --region "$REGION"

  sync_gateway_cors

  if [ "$SKIP_INVALIDATION" = false ]; then
    local distribution_id
    distribution_id="$(find_distribution_id)"
    if [ -n "$distribution_id" ] && [ "$distribution_id" != "None" ]; then
      echo -e "${YELLOW}[Frontend] Creating CloudFront invalidation...${NC}"
      aws cloudfront create-invalidation \
        --distribution-id "$distribution_id" \
        --paths "/*" >/dev/null
      echo "  Distribution: $distribution_id"
    else
      echo -e "${YELLOW}[Frontend] CloudFront distribution id not found, skipping invalidation${NC}"
    fi
  fi

  echo -e "${GREEN}[Frontend] Deploy complete${NC}"
  echo "  S3 bucket:   ${S3_BUCKET}"
  echo "  CloudFront:  ${FRONTEND_URL}"
}

if [ "$DEPLOY_BACKEND" = true ]; then
  deploy_backend
  echo ""
fi

if [ "$DEPLOY_FRONTEND" = true ]; then
  deploy_frontend
  echo ""
fi

echo -e "${GREEN}Redeploy finished successfully.${NC}"
echo "Backend API: $API_URL"
echo "Frontend URL: $FRONTEND_URL"
echo ""
echo "Recommended smoke tests:"
echo "  1. Open ${FRONTEND_URL}"
echo "  2. Log in and verify /costs widgets stop returning 500s"
echo "  3. Check ECS logs if backend health is still failing"
