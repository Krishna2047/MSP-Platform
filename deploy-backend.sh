#!/bin/bash
set -e

AWS_REGION="ap-northeast-2"
AWS_ACCOUNT="711560820682"
ECR_REPO="msp-assistant-backend"
ECR_URL="${AWS_ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com"

echo "Building Docker image..."
docker build -t ${ECR_REPO}:latest -f backend/Dockerfile backend/

echo "Tagging image for ECR..."
docker tag ${ECR_REPO}:latest ${ECR_URL}/${ECR_REPO}:latest

echo "Logging into ECR..."
aws ecr get-login-password --region ${AWS_REGION} | docker login --username AWS --password-stdin ${ECR_URL}

echo "Pushing to ECR..."
docker push ${ECR_URL}/${ECR_REPO}:latest

echo "Triggering ECS service update..."
CLUSTER="MSPAssistantBackendStack-BackendServiceclusterCF9C4FF3-RgG2tI7MDm3b"
SERVICE="MSPAssistantBackendStack-BackendServiceserviceServiceF1EBE754-0tumUriRrtXl"
aws ecs update-service \
  --cluster ${CLUSTER} \
  --service ${SERVICE} \
  --region ${AWS_REGION} \
  --force-new-deployment

echo "Backend deployment initiated!"
echo "Waiting 90 seconds for ECS task to roll out..."
sleep 90

echo "Deployment complete. Check CloudWatch Logs for errors."
