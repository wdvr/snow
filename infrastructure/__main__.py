"""
Snow Quality Tracker - AWS Infrastructure

This Pulumi program defines the AWS infrastructure for the Snow Quality Tracker app:
- S3 bucket for Pulumi state storage
- DynamoDB tables for data storage
- API Gateway for REST API
- Lambda functions for weather processing
- IAM roles and policies
- CloudWatch for monitoring
- EKS cluster with Grafana/Prometheus (staging/prod only)
"""

import json

import pulumi
import pulumi_aws as aws

from monitoring import create_monitoring_stack, create_api_gateway_monitoring

# Get configuration values
config = pulumi.Config()
app_name = config.get("appName") or "snow-tracker"
environment = config.get("env") or "dev"
aws_config = pulumi.Config("aws")
aws_region = aws_config.get("region") or "us-west-2"

# Get AWS account ID for unique bucket names
caller_identity = aws.get_caller_identity()

# Create tags for all resources
tags = {
    "Project": "Snow Quality Tracker",
    "Environment": environment,
    "ManagedBy": "Pulumi",
}

# S3 Bucket for Pulumi State Storage
# Note: This bucket is shared across all environments for state storage
# Use get_bucket to check if it exists, otherwise create it
state_bucket_name = f"{app_name}-pulumi-state-{aws_region}"

# Try to get existing bucket, create if it doesn't exist
try:
    existing_bucket = aws.s3.get_bucket(bucket=state_bucket_name)
    pulumi_state_bucket = aws.s3.BucketV2.get(
        f"{app_name}-pulumi-state",
        id=state_bucket_name,
    )
    pulumi.log.info(f"Using existing S3 bucket: {state_bucket_name}")
except Exception:
    # Bucket doesn't exist, create it
    pulumi_state_bucket = aws.s3.BucketV2(
        f"{app_name}-pulumi-state",
        bucket=state_bucket_name,
        tags=tags,
    )

    # Enable versioning
    aws.s3.BucketVersioningV2(
        f"{app_name}-pulumi-state-versioning",
        bucket=pulumi_state_bucket.id,
        versioning_configuration=aws.s3.BucketVersioningV2VersioningConfigurationArgs(
            status="Enabled"
        ),
    )

    # Enable server-side encryption
    aws.s3.BucketServerSideEncryptionConfigurationV2(
        f"{app_name}-pulumi-state-encryption",
        bucket=pulumi_state_bucket.id,
        rules=[
            aws.s3.BucketServerSideEncryptionConfigurationV2RuleArgs(
                apply_server_side_encryption_by_default=aws.s3.BucketServerSideEncryptionConfigurationV2RuleApplyServerSideEncryptionByDefaultArgs(
                    sse_algorithm="AES256"
                )
            )
        ],
    )

    # Add lifecycle rules
    aws.s3.BucketLifecycleConfigurationV2(
        f"{app_name}-pulumi-state-lifecycle",
        bucket=pulumi_state_bucket.id,
        rules=[
            aws.s3.BucketLifecycleConfigurationV2RuleArgs(
                id="cleanup-old-versions",
                status="Enabled",
                noncurrent_version_expiration=aws.s3.BucketLifecycleConfigurationV2RuleNoncurrentVersionExpirationArgs(
                    noncurrent_days=90
                ),
            )
        ],
    )

    pulumi.log.info(f"Created new S3 bucket: {state_bucket_name}")

# Block public access on state bucket
pulumi_state_bucket_public_access_block = aws.s3.BucketPublicAccessBlock(
    f"{app_name}-pulumi-state-public-access-block",
    bucket=pulumi_state_bucket.id,
    block_public_acls=True,
    block_public_policy=True,
    ignore_public_acls=True,
    restrict_public_buckets=True,
)

# DynamoDB Tables
resorts_table = aws.dynamodb.Table(
    f"{app_name}-resorts-{environment}",
    name=f"{app_name}-resorts-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="resort_id",
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "country", "type": "S"},
        {"name": "geo_hash", "type": "S"},
    ],
    global_secondary_indexes=[
        {"name": "CountryIndex", "hash_key": "country", "projection_type": "ALL"},
        {"name": "GeoHashIndex", "hash_key": "geo_hash", "projection_type": "ALL"},
    ],
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

weather_conditions_table = aws.dynamodb.Table(
    f"{app_name}-weather-conditions-{environment}",
    name=f"{app_name}-weather-conditions-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="resort_id",
    range_key="timestamp",
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "timestamp", "type": "S"},
        {"name": "elevation_level", "type": "S"},
    ],
    global_secondary_indexes=[
        {
            "name": "ElevationIndex",
            "hash_key": "elevation_level",
            "range_key": "timestamp",
            "projection_type": "ALL",
        }
    ],
    ttl={"attribute_name": "ttl", "enabled": True},
    tags=tags,
)

user_preferences_table = aws.dynamodb.Table(
    f"{app_name}-user-preferences-{environment}",
    name=f"{app_name}-user-preferences-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="user_id",
    attributes=[{"name": "user_id", "type": "S"}],
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

feedback_table = aws.dynamodb.Table(
    f"{app_name}-feedback-{environment}",
    name=f"{app_name}-feedback-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="feedback_id",
    attributes=[
        {"name": "feedback_id", "type": "S"},
        {"name": "status", "type": "S"},
        {"name": "created_at", "type": "S"},
    ],
    global_secondary_indexes=[
        {
            "name": "StatusIndex",
            "hash_key": "status",
            "range_key": "created_at",
            "projection_type": "ALL",
        }
    ],
    tags=tags,
)

# Device tokens table for push notifications (APNs)
device_tokens_table = aws.dynamodb.Table(
    f"{app_name}-device-tokens-{environment}",
    name=f"{app_name}-device-tokens-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="user_id",
    range_key="device_id",
    attributes=[
        {"name": "user_id", "type": "S"},
        {"name": "device_id", "type": "S"},
    ],
    ttl={"attribute_name": "ttl", "enabled": True},
    tags=tags,
)

# Snow summary table for persisting accumulated snow data
# This table survives weather conditions TTL expiration
# Stores season-long accumulation and last freeze dates
snow_summary_table = aws.dynamodb.Table(
    f"{app_name}-snow-summary-{environment}",
    name=f"{app_name}-snow-summary-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="resort_id",
    range_key="elevation_level",  # base, mid, top
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "elevation_level", "type": "S"},
    ],
    # NO TTL - this data persists forever for season-long tracking
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

# Daily snow history table - stores one record per resort per day for charting
daily_history_table = aws.dynamodb.Table(
    f"{app_name}-daily-history-{environment}",
    name=f"{app_name}-daily-history-{environment}",
    hash_key="resort_id",
    range_key="date",
    billing_mode="PAY_PER_REQUEST",
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "date", "type": "S"},  # YYYY-MM-DD format
    ],
    # NO TTL - this data persists for season-over-season comparisons
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

# Resort events table for tracking events at resorts
resort_events_table = aws.dynamodb.Table(
    f"{app_name}-resort-events-{environment}",
    name=f"{app_name}-resort-events-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="resort_id",
    range_key="event_id",
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "event_id", "type": "S"},
        {"name": "event_date", "type": "S"},
    ],
    global_secondary_indexes=[
        {
            "name": "EventDateIndex",
            "hash_key": "resort_id",
            "range_key": "event_date",
            "projection_type": "ALL",
        }
    ],
    ttl={"attribute_name": "ttl", "enabled": True},
    tags=tags,
)

# Chat table for AI-powered resort chat conversations
chat_table = aws.dynamodb.Table(
    f"{app_name}-chat-{environment}",
    name=f"{app_name}-chat-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="conversation_id",
    range_key="message_id",
    attributes=[
        {"name": "conversation_id", "type": "S"},
        {"name": "message_id", "type": "S"},
        {"name": "user_id", "type": "S"},
        {"name": "created_at", "type": "S"},
    ],
    global_secondary_indexes=[
        {
            "name": "user_id-index",
            "hash_key": "user_id",
            "range_key": "created_at",
            "projection_type": "ALL",
        }
    ],
    ttl={"attribute_name": "expires_at", "enabled": True},
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

# Chat IP rate limit table for anonymous user throttling
chat_rate_limit_table = aws.dynamodb.Table(
    f"{app_name}-chat-rate-limit-{environment}",
    name=f"snow-tracker-chat-rate-limit-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="ip_address",
    attributes=[
        aws.dynamodb.TableAttributeArgs(name="ip_address", type="S"),
    ],
    ttl=aws.dynamodb.TableTtlArgs(
        enabled=True,
        attribute_name="expires_at",
    ),
    tags=tags,
)

# Weather API daily budgets, circuit breakers and resort demand
# (see backend/src/services/api_budget.py)
api_budget_table = aws.dynamodb.Table(
    f"{app_name}-api-budget-{environment}",
    name=f"{app_name}-api-budget-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="pk",
    attributes=[
        aws.dynamodb.TableAttributeArgs(name="pk", type="S"),
    ],
    ttl=aws.dynamodb.TableTtlArgs(
        enabled=True,
        attribute_name="expires_at",
    ),
    tags=tags,
)

# Refresh discipline for the weather pipeline: resorts without demand refresh
# every coldRefreshHours; daily hard budgets per provider
# Prod: 12h keeps Open-Meteo forecast calls under the 10k/day free tier while
# viewed/favorited resorts stay hourly (~7.8k/day at 950 in-season resorts and
# 32 demand resorts; crosses 10k at ~65 demand resorts, then use 24)
# Non-prod schedules run every 6h (and are usually disabled): refresh all
# resorts on each run there, or most would never be refreshed
cold_refresh_hours = config.get("coldRefreshHours") or (
    "12" if environment == "prod" else "1"
)
weatherkit_daily_budget = config.get("weatherKitDailyBudget") or "15000"
openmeteo_daily_budget = config.get("openMeteoDailyBudget") or "30000"

# Condition reports table for user-submitted resort condition reports
condition_reports_table = aws.dynamodb.Table(
    f"{app_name}-condition-reports-{environment}",
    name=f"{app_name}-condition-reports-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="resort_id",
    range_key="report_id",
    attributes=[
        {"name": "resort_id", "type": "S"},
        {"name": "report_id", "type": "S"},
        {"name": "user_id", "type": "S"},
        {"name": "created_at", "type": "S"},
    ],
    global_secondary_indexes=[
        {
            "name": "user_id-index",
            "hash_key": "user_id",
            "range_key": "created_at",
            "projection_type": "ALL",
        }
    ],
    ttl={"attribute_name": "expires_at", "enabled": True},
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

# Chat suggestions table for dynamic AI chat prompt suggestions
chat_suggestions_table = aws.dynamodb.Table(
    f"{app_name}-chat-suggestions-{environment}",
    name=f"{app_name}-chat-suggestions-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="suggestion_id",
    attributes=[
        {"name": "suggestion_id", "type": "S"},
    ],
    tags=tags,
)

# Notification history table for in-app alert history
notifications_table = aws.dynamodb.Table(
    f"{app_name}-notifications-{environment}",
    name=f"{app_name}-notifications-{environment}",
    billing_mode="PAY_PER_REQUEST",
    hash_key="user_id",
    range_key="notification_id",
    attributes=[
        {"name": "user_id", "type": "S"},
        {"name": "notification_id", "type": "S"},
    ],
    ttl={"attribute_name": "expires_at", "enabled": True},
    point_in_time_recovery=aws.dynamodb.TablePointInTimeRecoveryArgs(enabled=True),
    tags=tags,
)

# IAM Role for Lambda functions
lambda_role = aws.iam.Role(
    f"{app_name}-lambda-role-{environment}",
    assume_role_policy="""{
        "Version": "2012-10-17",
        "Statement": [
            {
                "Action": "sts:AssumeRole",
                "Effect": "Allow",
                "Principal": {
                    "Service": "lambda.amazonaws.com"
                }
            }
        ]
    }""",
    tags=tags,
)

# Website bucket name pattern for static JSON API (account_id is a plain string from get_caller_identity)
website_bucket_name = f"{app_name}-website-{environment}-{caller_identity.account_id}"

# IAM Policy for Lambda to access DynamoDB and CloudWatch
lambda_policy = aws.iam.RolePolicy(
    f"{app_name}-lambda-policy-{environment}",
    role=lambda_role.id,
    policy=pulumi.Output.all(
        resorts_table.arn,
        weather_conditions_table.arn,
        user_preferences_table.arn,
        feedback_table.arn,
        device_tokens_table.arn,
        resort_events_table.arn,
        snow_summary_table.arn,
        chat_table.arn,
        condition_reports_table.arn,
        daily_history_table.arn,
        chat_rate_limit_table.arn,
        chat_suggestions_table.arn,
        notifications_table.arn,
    ).apply(
        lambda arns: f"""{{
        "Version": "2012-10-17",
        "Statement": [
            {{
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents"
                ],
                "Resource": "arn:aws:logs:*:*:*"
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:Query",
                    "dynamodb:Scan",
                    "dynamodb:BatchGetItem",
                    "dynamodb:BatchWriteItem"
                ],
                "Resource": [
                    "{arns[0]}",
                    "{arns[1]}",
                    "{arns[2]}",
                    "{arns[3]}",
                    "{arns[4]}",
                    "{arns[5]}",
                    "{arns[6]}",
                    "{arns[7]}",
                    "{arns[8]}",
                    "{arns[9]}",
                    "{arns[10]}",
                    "{arns[11]}",
                    "{arns[12]}",
                    "{arns[0]}/index/*",
                    "{arns[1]}/index/*",
                    "{arns[2]}/index/*",
                    "{arns[3]}/index/*",
                    "{arns[4]}/index/*",
                    "{arns[5]}/index/*",
                    "{arns[6]}/index/*",
                    "{arns[7]}/index/*",
                    "{arns[8]}/index/*",
                    "{arns[9]}/index/*",
                    "{arns[10]}/index/*",
                    "{arns[11]}/index/*",
                    "{arns[12]}/index/*"
                ]
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "lambda:InvokeFunction"
                ],
                "Resource": "arn:aws:lambda:*:*:function:snow-tracker-*"
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "sns:CreatePlatformEndpoint",
                    "sns:Publish",
                    "sns:GetEndpointAttributes",
                    "sns:SetEndpointAttributes"
                ],
                "Resource": "*"
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "s3:PutObject",
                    "s3:GetObject",
                    "s3:ListBucket"
                ],
                "Resource": [
                    "arn:aws:s3:::snow-tracker-pulumi-state-us-west-2",
                    "arn:aws:s3:::snow-tracker-pulumi-state-us-west-2/scraper-results/*",
                    "arn:aws:s3:::snow-tracker-pulumi-state-us-west-2/resort-versions/*",
                    "arn:aws:s3:::{website_bucket_name}",
                    "arn:aws:s3:::{website_bucket_name}/data/*",
                    "arn:aws:s3:::{website_bucket_name}/raw-data/*"
                ]
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "cloudwatch:PutMetricData"
                ],
                "Resource": "*"
            }},
            {{
                "Effect": "Allow",
                "Action": [
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream"
                ],
                "Resource": [
                    "arn:aws:bedrock:*::foundation-model/anthropic.claude-*",
                    "arn:aws:bedrock:*:*:inference-profile/us.anthropic.claude-*"
                ]
            }}
        ]
    }}"""
    ),
)

# CloudWatch Log Group for Lambda functions
log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-lambda-logs-{environment}",
    name=f"/aws/lambda/{app_name}-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Weather processor log group
weather_processor_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-weather-processor-logs-{environment}",
    name=f"/aws/lambda/{app_name}-weather-processor-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Lambda function for weather data processing
# Note: The actual code package is deployed separately via CI/CD
# Placeholder code that will be replaced by CI/CD
placeholder_lambda_code = """
def handler(event, context):
    return {
        'statusCode': 200,
        'body': 'Placeholder - deploy actual code via CI/CD'
    }
"""

# SNS Topic for new resort notifications (must be defined before Lambdas that use it)
new_resorts_topic = aws.sns.Topic(
    f"{app_name}-new-resorts-{environment}",
    name=f"{app_name}-new-resorts-{environment}",
    tags=tags,
)

# Email subscription for new resort notifications (only in prod)
if environment == "prod":
    new_resorts_email_subscription = aws.sns.TopicSubscription(
        f"{app_name}-new-resorts-email-{environment}",
        topic=new_resorts_topic.arn,
        protocol="email",
        endpoint="wouterdevriendt@gmail.com",
    )

lambda_api_budget_policy = aws.iam.RolePolicy(
    f"{app_name}-lambda-api-budget-policy-{environment}",
    role=lambda_role.id,
    policy=api_budget_table.arn.apply(
        lambda arn: json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "dynamodb:GetItem",
                            "dynamodb:PutItem",
                            "dynamodb:UpdateItem",
                            "dynamodb:Scan",
                        ],
                        "Resource": arn,
                    }
                ],
            }
        )
    ),
)

weather_processor_lambda = aws.lambda_.Function(
    f"{app_name}-weather-processor-{environment}",
    name=f"{app_name}-weather-processor-{environment}",
    role=lambda_role.arn,
    handler="handlers.weather_processor.weather_processor_handler",
    runtime="python3.12",
    timeout=600,  # 10 minutes for processing all resorts (scaled for 1000+ resorts)
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "WEATHER_CONDITIONS_TABLE": f"{app_name}-weather-conditions-{environment}",
            "AWS_REGION_NAME": aws_region,
            # Parallel processing: enabled by default for 1000+ resort scale
            "PARALLEL_PROCESSING": config.get("parallelWeatherProcessing") or "true",
            "WEATHER_WORKER_LAMBDA": f"{app_name}-weather-worker-{environment}",
            # Static JSON API generation (uploads to website bucket)
            "ENABLE_STATIC_JSON": config.get("enableStaticJson") or "true",
            "WEBSITE_BUCKET": website_bucket_name,
            "SNOW_SUMMARY_TABLE": f"{app_name}-snow-summary-{environment}",
            "DAILY_HISTORY_TABLE": f"{app_name}-daily-history-{environment}",
            "WEATHER_API_KEY": config.get_secret("weatherApiKey") or "",
            "API_BUDGET_TABLE": api_budget_table.name,
            "USER_PREFERENCES_TABLE": f"{app_name}-user-preferences-{environment}",
            "COLD_REFRESH_HOURS": cold_refresh_hours,
            "WEATHERKIT_DAILY_BUDGET": weatherkit_daily_budget,
            # Multi-source weather data
            "ENABLE_SNOWFORECAST": "true",
            "ENABLE_WEATHERKIT": config.get("enableWeatherKit") or "false",
            "WEATHERKIT_KEY_ID": config.get("weatherKitKeyId") or "",
            "WEATHERKIT_TEAM_ID": config.get("weatherKitTeamId") or "",
            "WEATHERKIT_SERVICE_ID": config.get("weatherKitServiceId") or "",
            "WEATHERKIT_PRIVATE_KEY": config.get_secret("weatherKitPrivateKey")
            or config.get_secret("apnsPrivateKey")
            or "",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[lambda_role, weather_processor_log_group]),
)

# Weather worker log group (for parallel processing)
weather_worker_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-weather-worker-logs-{environment}",
    name=f"/aws/lambda/{app_name}-weather-worker-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Weather worker Lambda (for parallel processing - one per region)
weather_worker_lambda = aws.lambda_.Function(
    f"{app_name}-weather-worker-{environment}",
    name=f"{app_name}-weather-worker-{environment}",
    role=lambda_role.arn,
    handler="handlers.weather_worker.weather_worker_handler",
    runtime="python3.12",
    timeout=600,  # 10 minutes per region batch (scaled for large regions)
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "WEATHER_CONDITIONS_TABLE": f"{app_name}-weather-conditions-{environment}",
            "AWS_REGION_NAME": aws_region,
            "ENABLE_SCRAPING": "true",
            "API_BUDGET_TABLE": api_budget_table.name,
            "WEATHERKIT_DAILY_BUDGET": weatherkit_daily_budget,
            "OPENMETEO_DAILY_BUDGET": openmeteo_daily_budget,
            "SNOW_SUMMARY_TABLE": f"{app_name}-snow-summary-{environment}",
            "DAILY_HISTORY_TABLE": f"{app_name}-daily-history-{environment}",
            "WEBSITE_BUCKET": website_bucket_name,
            # Multi-source weather data
            "ENABLE_SNOWFORECAST": "true",
            "ENABLE_WEATHERKIT": config.get("enableWeatherKit") or "false",
            "WEATHERKIT_KEY_ID": config.get("weatherKitKeyId") or "",
            "WEATHERKIT_TEAM_ID": config.get("weatherKitTeamId") or "",
            "WEATHERKIT_SERVICE_ID": config.get("weatherKitServiceId") or "",
            "WEATHERKIT_PRIVATE_KEY": config.get_secret("weatherKitPrivateKey")
            or config.get_secret("apnsPrivateKey")
            or "",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[lambda_role, weather_worker_log_group]),
)

# A failed or timed-out worker is not retried: the next scheduled run picks
# the resorts up again, and retries only multiply external API calls.
weather_worker_invoke_config = aws.lambda_.FunctionEventInvokeConfig(
    f"{app_name}-weather-worker-invoke-config-{environment}",
    function_name=weather_worker_lambda.name,
    maximum_retry_attempts=0,
)

# CloudWatch Events rule to trigger weather processor every hour
weather_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-weather-schedule-{environment}",
    name=f"{app_name}-weather-schedule-{environment}",
    description="Trigger weather data fetch periodically",
    schedule_expression="rate(1 hour)" if environment == "prod" else "rate(6 hours)",
    is_enabled=True,
    tags=tags,
)

# Permission for CloudWatch Events to invoke the Lambda
weather_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-weather-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=weather_processor_lambda.name,
    principal="events.amazonaws.com",
    source_arn=weather_schedule_rule.arn,
)

# CloudWatch Events target to invoke the weather processor Lambda
weather_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-weather-schedule-target-{environment}",
    rule=weather_schedule_rule.name,
    arn=weather_processor_lambda.arn,
)

# =============================================================================
# Static JSON Generator Lambda - Generates pre-computed JSON for edge caching
# =============================================================================

# Static JSON generator log group
static_json_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-static-json-logs-{environment}",
    name=f"/aws/lambda/{app_name}-static-json-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Static JSON generator Lambda
static_json_lambda = aws.lambda_.Function(
    f"{app_name}-static-json-{environment}",
    name=f"{app_name}-static-json-{environment}",
    role=lambda_role.arn,
    handler="handlers.static_json_handler.static_json_handler",
    runtime="python3.12",
    timeout=900,  # 15 minutes for 1000+ resorts
    memory_size=256,  # Actual usage: ~144MB
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "WEATHER_CONDITIONS_TABLE": f"{app_name}-weather-conditions-{environment}",
            "WEBSITE_BUCKET": website_bucket_name,
            "AWS_REGION_NAME": aws_region,
            "COLD_REFRESH_HOURS": cold_refresh_hours,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[lambda_role, static_json_log_group]),
)

# Schedule static JSON generation 15 minutes after weather processor
# This gives enough time for all parallel workers to complete
static_json_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-static-json-schedule-{environment}",
    name=f"{app_name}-static-json-schedule-{environment}",
    description="Generate static JSON API files 15 minutes after each hour",
    schedule_expression="cron(15 * * * ? *)",  # 15 minutes past every hour
    tags=tags,
)

# Permission for CloudWatch Events to invoke the static JSON Lambda
static_json_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-static-json-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=static_json_lambda.name,
    principal="events.amazonaws.com",
    source_arn=static_json_schedule_rule.arn,
)

# CloudWatch Events target for static JSON generation
static_json_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-static-json-schedule-target-{environment}",
    rule=static_json_schedule_rule.name,
    arn=static_json_lambda.arn,
)

# =============================================================================
# Snow-Forecast Prefetch Lambda - Scrapes Snow-Forecast for all resorts
# =============================================================================

# Snow-Forecast prefetch log group
snowforecast_prefetch_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-snowforecast-prefetch-logs-{environment}",
    name=f"/aws/lambda/{app_name}-snowforecast-prefetch-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Snow-Forecast prefetch Lambda
snowforecast_prefetch_lambda = aws.lambda_.Function(
    f"{app_name}-snowforecast-prefetch-{environment}",
    name=f"{app_name}-snowforecast-prefetch-{environment}",
    role=lambda_role.arn,
    handler="handlers.snowforecast_prefetch.snowforecast_prefetch_handler",
    runtime="python3.12",
    timeout=900,  # 15 minutes for sequential scraping with 1s delay
    memory_size=128,  # Actual usage: ~46MB
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "WEBSITE_BUCKET": website_bucket_name,
            "AWS_REGION_NAME": aws_region,
            "ENABLE_SNOWFORECAST": "true",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, snowforecast_prefetch_log_group]
    ),
)

# Schedule Snow-Forecast prefetch every 6 hours
snowforecast_prefetch_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-snowforecast-prefetch-schedule-{environment}",
    name=f"{app_name}-snowforecast-prefetch-schedule-{environment}",
    description="Prefetch Snow-Forecast data every 6 hours",
    schedule_expression="rate(6 hours)",
    tags=tags,
)

# Permission for CloudWatch Events to invoke the Snow-Forecast prefetch Lambda
snowforecast_prefetch_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-snowforecast-prefetch-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=snowforecast_prefetch_lambda.name,
    principal="events.amazonaws.com",
    source_arn=snowforecast_prefetch_schedule_rule.arn,
)

# CloudWatch Events target for Snow-Forecast prefetch
snowforecast_prefetch_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-snowforecast-prefetch-schedule-target-{environment}",
    rule=snowforecast_prefetch_schedule_rule.name,
    target_id=f"sf-prefetch-{environment}",  # Explicit short target_id (<64 chars)
    arn=snowforecast_prefetch_lambda.arn,
)

# =============================================================================
# Season Dates Refresh Lambda - Resort opening/closing dates from OnTheSnow
# =============================================================================

season_dates_refresh_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-season-dates-refresh-logs-{environment}",
    name=f"/aws/lambda/{app_name}-season-dates-refresh-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Writes data/season-dates.json to the website bucket; the API handler and
# static JSON generator merge it into the resort payload.
season_dates_refresh_lambda = aws.lambda_.Function(
    f"{app_name}-season-dates-refresh-{environment}",
    name=f"{app_name}-season-dates-refresh-{environment}",
    role=lambda_role.arn,
    handler="handlers.season_dates_refresh.season_dates_refresh_handler",
    runtime="python3.12",
    timeout=900,  # A few hundred OnTheSnow pages, 4 at a time
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "WEBSITE_BUCKET": website_bucket_name,
            "AWS_REGION_NAME": aws_region,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, season_dates_refresh_log_group]
    ),
)

# Season dates move with the weather (openings get pushed back), so refresh
# twice a day.
season_dates_refresh_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-season-dates-refresh-schedule-{environment}",
    name=f"{app_name}-season-dates-refresh-schedule-{environment}",
    description="Refresh resort season opening/closing dates every 12 hours",
    schedule_expression="rate(12 hours)",
    tags=tags,
)

season_dates_refresh_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-season-dates-refresh-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=season_dates_refresh_lambda.name,
    principal="events.amazonaws.com",
    source_arn=season_dates_refresh_schedule_rule.arn,
)

season_dates_refresh_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-season-dates-refresh-schedule-target-{environment}",
    rule=season_dates_refresh_schedule_rule.name,
    target_id=f"season-dates-{environment}",
    arn=season_dates_refresh_lambda.arn,
)

# =============================================================================
# Scraper Lambdas - Parallel resort scraping by country
# =============================================================================

# Scraper orchestrator log group
scraper_orchestrator_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-scraper-orchestrator-logs-{environment}",
    name=f"/aws/lambda/{app_name}-scraper-orchestrator-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Scraper orchestrator Lambda
scraper_orchestrator_lambda = aws.lambda_.Function(
    f"{app_name}-scraper-orchestrator-{environment}",
    name=f"{app_name}-scraper-orchestrator-{environment}",
    role=lambda_role.arn,
    handler="handlers.scraper_orchestrator.scraper_orchestrator_handler",
    runtime="python3.12",
    timeout=60,  # Orchestrator just dispatches, doesn't do heavy work
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "SCRAPER_WORKER_LAMBDA": f"{app_name}-scraper-worker-{environment}",
            "RESULTS_BUCKET": state_bucket_name,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "AWS_REGION_NAME": aws_region,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, scraper_orchestrator_log_group]
    ),
)

# Scraper worker log group
scraper_worker_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-scraper-worker-logs-{environment}",
    name=f"/aws/lambda/{app_name}-scraper-worker-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Scraper worker Lambda (processes one country)
scraper_worker_lambda = aws.lambda_.Function(
    f"{app_name}-scraper-worker-{environment}",
    name=f"{app_name}-scraper-worker-{environment}",
    role=lambda_role.arn,
    handler="handlers.scraper_worker.scraper_worker_handler",
    runtime="python3.12",
    timeout=600,  # 10 minutes per country (some countries have many resorts)
    memory_size=256,  # Actual usage: ~165MB
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESULTS_BUCKET": state_bucket_name,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "AWS_REGION_NAME": aws_region,
            "NEW_RESORTS_TOPIC_ARN": new_resorts_topic.arn,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, scraper_worker_log_group, new_resorts_topic]
    ),
)

# Daily scraper schedule (06:00 UTC - delta mode by default, full on 1st of month)
scraper_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-scraper-schedule-{environment}",
    name=f"{app_name}-scraper-schedule-{environment}",
    description="Trigger resort scraping daily at 06:00 UTC",
    schedule_expression="cron(0 6 * * ? *)",
    tags=tags,
)

# Permission for CloudWatch Events to invoke the scraper orchestrator
scraper_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-scraper-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=scraper_orchestrator_lambda.name,
    principal="events.amazonaws.com",
    source_arn=scraper_schedule_rule.arn,
)

# CloudWatch Events target for scraper
scraper_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-scraper-schedule-target-{environment}",
    rule=scraper_schedule_rule.name,
    arn=scraper_orchestrator_lambda.arn,
)

# =============================================================================
# Scraper Results Processor Lambda - Processes S3 results into DynamoDB
# =============================================================================

# Log group for scraper results processor
scraper_results_processor_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-scraper-results-processor-logs-{environment}",
    name=f"/aws/lambda/{app_name}-scraper-results-processor-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Scraper results processor Lambda
scraper_results_processor_lambda = aws.lambda_.Function(
    f"{app_name}-scraper-results-processor-{environment}",
    name=f"{app_name}-scraper-results-processor-{environment}",
    role=lambda_role.arn,
    handler="handlers.scraper_orchestrator.process_scraper_results_handler",
    runtime="python3.12",
    timeout=300,  # 5 minutes to process results
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESULTS_BUCKET": state_bucket_name,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "AWS_REGION_NAME": aws_region,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, scraper_results_processor_log_group]
    ),
)

# Schedule to process results 1 hour after scraper (07:00 UTC) - staging only
# Prod requires manual approval
if environment == "staging":
    scraper_results_schedule_rule = aws.cloudwatch.EventRule(
        f"{app_name}-scraper-results-schedule-{environment}",
        name=f"{app_name}-scraper-results-schedule-{environment}",
        description="Process scraper results daily at 07:00 UTC (1 hour after scraper)",
        schedule_expression="cron(0 7 * * ? *)",
        tags=tags,
    )

    scraper_results_schedule_permission = aws.lambda_.Permission(
        f"{app_name}-scraper-results-schedule-permission-{environment}",
        action="lambda:InvokeFunction",
        function=scraper_results_processor_lambda.name,
        principal="events.amazonaws.com",
        source_arn=scraper_results_schedule_rule.arn,
    )

    # Pass yesterday's job_id pattern to process
    scraper_results_schedule_target = aws.cloudwatch.EventTarget(
        f"{app_name}-scraper-results-schedule-target-{environment}",
        rule=scraper_results_schedule_rule.name,
        arn=scraper_results_processor_lambda.arn,
        input='{"process_latest": true}',
    )

# =============================================================================
# Version Consolidator Lambda - Aggregates scraper results into versioned snapshots
# =============================================================================

# Log group for version consolidator
version_consolidator_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-version-consolidator-logs-{environment}",
    name=f"/aws/lambda/{app_name}-version-consolidator-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Version consolidator Lambda
# SNS Topic for resort updates notifications
resort_updates_topic = aws.sns.Topic(
    f"{app_name}-resort-updates-{environment}",
    name=f"{app_name}-resort-updates-{environment}",
    tags=tags,
)

version_consolidator_lambda = aws.lambda_.Function(
    f"{app_name}-version-consolidator-{environment}",
    name=f"{app_name}-version-consolidator-{environment}",
    role=lambda_role.arn,
    handler="handlers.version_consolidator.version_consolidator_handler",
    runtime="python3.12",
    timeout=300,  # 5 minutes to consolidate results
    memory_size=256,  # Actual usage: ~143MB
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESULTS_BUCKET": state_bucket_name,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "AWS_REGION_NAME": aws_region,
            "RESORT_UPDATES_TOPIC_ARN": resort_updates_topic.arn,
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, version_consolidator_log_group]
    ),
)

# Schedule version consolidator at 07:00 UTC (1 hour after scraper) - all environments
# Creates versioned snapshots for review before deployment
version_consolidator_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-version-consolidator-schedule-{environment}",
    name=f"{app_name}-version-consolidator-schedule-{environment}",
    description="Consolidate scraper results into versioned database snapshot at 07:00 UTC",
    schedule_expression="cron(0 7 * * ? *)",
    tags=tags,
)

version_consolidator_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-vers-cons-schedule-perm-{environment}",
    action="lambda:InvokeFunction",
    function=version_consolidator_lambda.name,
    principal="events.amazonaws.com",
    source_arn=version_consolidator_schedule_rule.arn,
)

version_consolidator_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-vers-cons-sched-target-{environment}",
    rule=version_consolidator_schedule_rule.name,
    target_id=f"vers-cons-{environment}",  # Explicit short target_id
    arn=version_consolidator_lambda.arn,
    input='{"process_latest": true}',
)

# =============================================================================
# Notification Processor Lambda - Sends push notifications for snow/events
# =============================================================================

# Log group for notification processor
notification_processor_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-notification-processor-logs-{environment}",
    name=f"/aws/lambda/{app_name}-notification-processor-{environment}",
    retention_in_days=14,
    tags=tags,
)

# SNS Platform Application for APNs (iOS push notifications)
# APNs uses token-based authentication (.p8 key file)
# Required config:
#   pulumi config set --secret apnsPrivateKey "$(cat AuthKey_XXXXXX.p8)"
#   pulumi config set apnsKeyId "XXXXXXXXXX"
#   pulumi config set apnsTeamId "XXXXXXXXXX"
#   pulumi config set apnsBundleId "com.wouterdevriendt.snowtracker"

# Get APNs configuration (optional - only create platform app if credentials are set)
apns_private_key = config.get_secret("apnsPrivateKey")
apns_key_id = config.get("apnsKeyId")
apns_team_id = config.get("apnsTeamId") or "N324UX8D9M"  # Default to existing team ID
apns_bundle_id = config.get("apnsBundleId") or "com.wouterdevriendt.snowtracker"

# Only create APNs platform application if valid credentials are configured
# To configure: pulumi config set --secret apnsPrivateKey "$(cat AuthKey_XXXXXX.p8)"
#              pulumi config set apnsKeyId "XXXXXXXXXX"
apns_platform_app = None
apns_platform_app_arn = None

if apns_private_key and apns_key_id:
    apns_platform_app = aws.sns.PlatformApplication(
        f"{app_name}-apns-{environment}",
        name=f"{app_name}-apns-{environment}",
        # APNS_SANDBOX for dev builds (Xcode debug), APNS for TestFlight/App Store
        platform="APNS_SANDBOX" if environment != "prod" else "APNS",
        # Token-based authentication credentials
        platform_credential=apns_private_key,
        platform_principal=apns_key_id,
        # Token-based auth attributes
        apple_platform_team_id=apns_team_id,
        apple_platform_bundle_id=apns_bundle_id,
        # Note: SNS PlatformApplication does not support tags
    )
    apns_platform_app_arn = apns_platform_app.arn
else:
    pulumi.log.warn(
        "APNs credentials not configured. Push notifications will not work until configured."
    )

# Lambda function for notification processing
notification_processor_lambda = aws.lambda_.Function(
    f"{app_name}-notification-processor-{environment}",
    name=f"{app_name}-notification-processor-{environment}",
    role=lambda_role.arn,
    handler="handlers.notification_processor.notification_handler",
    runtime="python3.12",
    timeout=300,  # 5 minutes for processing all users
    memory_size=256,
    code=pulumi.AssetArchive(
        {
            "index.py": pulumi.StringAsset(placeholder_lambda_code),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "USER_PREFERENCES_TABLE": f"{app_name}-user-preferences-{environment}",
            "DEVICE_TOKENS_TABLE": f"{app_name}-device-tokens-{environment}",
            "WEATHER_CONDITIONS_TABLE": f"{app_name}-weather-conditions-{environment}",
            "RESORT_EVENTS_TABLE": f"{app_name}-resort-events-{environment}",
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "NOTIFICATIONS_TABLE": f"{app_name}-notifications-{environment}",
            "AWS_REGION_NAME": aws_region,
            # APNs platform ARN is optional - notifications will be skipped if not configured
            "APNS_PLATFORM_APP_ARN": apns_platform_app_arn
            if apns_platform_app_arn
            else "",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(
        depends_on=[lambda_role, notification_processor_log_group]
    ),
)

# CloudWatch Events rule to trigger notification processor every hour
notification_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-notification-schedule-{environment}",
    name=f"{app_name}-notification-schedule-{environment}",
    description="Trigger notification processor every hour",
    schedule_expression="rate(1 hour)",
    tags=tags,
)

# Permission for CloudWatch Events to invoke the notification Lambda
notification_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-notification-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=notification_processor_lambda.name,
    principal="events.amazonaws.com",
    source_arn=notification_schedule_rule.arn,
)

# CloudWatch Events target to invoke the notification processor Lambda
notification_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-notification-schedule-target-{environment}",
    rule=notification_schedule_rule.name,
    arn=notification_processor_lambda.arn,
)

# =============================================================================
# Weekly Snow Digest Schedule - Sends weekly summary every Monday 1am UTC
# (Sunday 5pm PST) reusing the notification processor Lambda
# =============================================================================

weekly_digest_schedule_rule = aws.cloudwatch.EventRule(
    f"{app_name}-weekly-digest-schedule-{environment}",
    name=f"{app_name}-weekly-digest-schedule-{environment}",
    description="Trigger weekly snow digest every Monday at 1am UTC (Sunday 5pm PST)",
    schedule_expression="cron(0 1 ? * MON *)",
    tags=tags,
)

# Permission for CloudWatch Events to invoke the notification Lambda for weekly digest
weekly_digest_schedule_permission = aws.lambda_.Permission(
    f"{app_name}-weekly-digest-schedule-permission-{environment}",
    action="lambda:InvokeFunction",
    function=notification_processor_lambda.name,
    principal="events.amazonaws.com",
    source_arn=weekly_digest_schedule_rule.arn,
)

# CloudWatch Events target with weekly_digest flag in the input payload
weekly_digest_schedule_target = aws.cloudwatch.EventTarget(
    f"{app_name}-weekly-digest-schedule-target-{environment}",
    rule=weekly_digest_schedule_rule.name,
    target_id=f"weekly-digest-{environment}",
    arn=notification_processor_lambda.arn,
    input='{"weekly_digest": true}',
)

# API Gateway REST API
api_gateway = aws.apigateway.RestApi(
    f"{app_name}-api-{environment}",
    name=f"{app_name}-api-{environment}",
    description=f"Snow Quality Tracker API - {environment}",
    tags=tags,
)

# Health check resource
health_resource = aws.apigateway.Resource(
    f"{app_name}-health-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_gateway.root_resource_id,
    path_part="health",
)

# Health check method (MOCK integration for simple health check)
health_method = aws.apigateway.Method(
    f"{app_name}-health-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=health_resource.id,
    http_method="GET",
    authorization="NONE",
)

# Health check integration (MOCK)
health_integration = aws.apigateway.Integration(
    f"{app_name}-health-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=health_resource.id,
    http_method=health_method.http_method,
    type="MOCK",
    request_templates={"application/json": '{"statusCode": 200}'},
)

# Health check method response
health_method_response = aws.apigateway.MethodResponse(
    f"{app_name}-health-method-response-{environment}",
    rest_api=api_gateway.id,
    resource_id=health_resource.id,
    http_method=health_method.http_method,
    status_code="200",
    response_models={"application/json": "Empty"},
)

# Health check integration response
health_integration_response = aws.apigateway.IntegrationResponse(
    f"{app_name}-health-integration-response-{environment}",
    rest_api=api_gateway.id,
    resource_id=health_resource.id,
    http_method=health_method.http_method,
    status_code="200",
    response_templates={
        "application/json": '{"status": "healthy", "environment": "'
        + environment
        + '"}'
    },
    opts=pulumi.ResourceOptions(depends_on=[health_integration]),
)

# =============================================================================
# API Handler Lambda and Routes
# =============================================================================

# API Handler Lambda - handles all /api/v1/* requests
api_handler_lambda = aws.lambda_.Function(
    f"{app_name}-api-handler-{environment}",
    name=f"{app_name}-api-handler-{environment}",
    role=lambda_role.arn,
    handler="handlers.api_handler.api_handler",
    runtime="python3.12",
    timeout=90,
    memory_size=512,  # Keep high for CPU/cold-start perf (actual usage: ~88MB)
    publish=False,
    code=pulumi.AssetArchive(
        {
            "api_handler.py": pulumi.StringAsset(
                """
import json
import boto3
import os
from decimal import Decimal

dynamodb = boto3.resource('dynamodb', region_name=os.environ.get('AWS_REGION_NAME', 'us-west-2'))

def decimal_default(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError

def handler(event, context):
    path = event.get('path', '')
    method = event.get('httpMethod', 'GET')
    path_params = event.get('pathParameters') or {}

    # CORS headers
    headers = {
        'Content-Type': 'application/json',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'GET, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type'
    }

    try:
        # GET /api/v1/resorts
        if path == '/api/v1/resorts' and method == 'GET':
            return get_resorts(headers)

        # GET /api/v1/resorts/{resortId}
        if path.startswith('/api/v1/resorts/') and '/conditions' not in path and method == 'GET':
            resort_id = path_params.get('resortId') or path.split('/')[-1]
            return get_resort(resort_id, headers)

        # GET /api/v1/resorts/{resortId}/conditions
        if '/conditions' in path and method == 'GET':
            parts = path.split('/')
            resort_id = path_params.get('resortId') or parts[-2]
            return get_conditions(resort_id, headers)

        # OPTIONS for CORS preflight
        if method == 'OPTIONS':
            return {'statusCode': 200, 'headers': headers, 'body': ''}

        return {
            'statusCode': 404,
            'headers': headers,
            'body': json.dumps({'error': 'Not found', 'path': path})
        }
    except Exception as e:
        return {
            'statusCode': 500,
            'headers': headers,
            'body': json.dumps({'error': str(e)})
        }

def get_resorts(headers):
    table = dynamodb.Table(os.environ['RESORTS_TABLE'])
    response = table.scan()
    items = response.get('Items', [])
    return {
        'statusCode': 200,
        'headers': headers,
        'body': json.dumps(items, default=decimal_default)
    }

def get_resort(resort_id, headers):
    table = dynamodb.Table(os.environ['RESORTS_TABLE'])
    response = table.get_item(Key={'resort_id': resort_id})
    item = response.get('Item')
    if not item:
        return {
            'statusCode': 404,
            'headers': headers,
            'body': json.dumps({'error': 'Resort not found'})
        }
    return {
        'statusCode': 200,
        'headers': headers,
        'body': json.dumps(item, default=decimal_default)
    }

def get_conditions(resort_id, headers):
    table = dynamodb.Table(os.environ['WEATHER_CONDITIONS_TABLE'])
    response = table.query(
        KeyConditionExpression='resort_id = :rid',
        ExpressionAttributeValues={':rid': resort_id},
        ScanIndexForward=False,
        Limit=10
    )
    items = response.get('Items', [])
    return {
        'statusCode': 200,
        'headers': headers,
        'body': json.dumps(items, default=decimal_default)
    }
"""
            ),
        }
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "RESORTS_TABLE": f"{app_name}-resorts-{environment}",
            "WEATHER_CONDITIONS_TABLE": f"{app_name}-weather-conditions-{environment}",
            "USER_PREFERENCES_TABLE": f"{app_name}-user-preferences-{environment}",
            "FEEDBACK_TABLE": f"{app_name}-feedback-{environment}",
            "DEVICE_TOKENS_TABLE": f"{app_name}-device-tokens-{environment}",
            "RESORT_EVENTS_TABLE": f"{app_name}-resort-events-{environment}",
            "CHAT_TABLE": f"{app_name}-chat-{environment}",
            "CHAT_RATE_LIMIT_TABLE_NAME": chat_rate_limit_table.name,
            "CONDITION_REPORTS_TABLE": f"{app_name}-condition-reports-{environment}",
            "SNOW_SUMMARY_TABLE": f"{app_name}-snow-summary-{environment}",
            "DAILY_HISTORY_TABLE": f"{app_name}-daily-history-{environment}",
            "CHAT_SUGGESTIONS_TABLE": f"{app_name}-chat-suggestions-{environment}",
            "NOTIFICATIONS_TABLE": f"{app_name}-notifications-{environment}",
            "API_BUDGET_TABLE": api_budget_table.name,
            "COLD_REFRESH_HOURS": cold_refresh_hours,
            "APNS_PLATFORM_APP_ARN": apns_platform_app_arn
            if apns_platform_app_arn
            else "",
            "WEBSITE_BUCKET": website_bucket_name,
            "AWS_REGION_NAME": aws_region,
            # JWT secret for authentication - set via: pulumi config set --secret jwtSecretKey "..."
            "JWT_SECRET_KEY": config.get_secret("jwtSecretKey") or "",
            # Apple Sign In - must match iOS bundle ID for JWT audience verification
            "APPLE_SIGNIN_CLIENT_ID": "com.wouterdevriendt.snowtracker",
            # Google OAuth Client ID for Google Sign In
            "GOOGLE_CLIENT_ID": "269334695221-p2i31pdp3n7ms7o7rpf6cb3vsdmc4ohs.apps.googleusercontent.com",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[lambda_role, log_group]),
)

# ---- Chat Streaming Lambda (Function URL with response streaming) ----
chat_stream_log_group = aws.cloudwatch.LogGroup(
    f"{app_name}-chat-stream-logs-{environment}",
    name=f"/aws/lambda/{app_name}-chat-stream-{environment}",
    retention_in_days=14,
    tags=tags,
)

# Lambda Web Adapter layer enables Python response streaming via FastAPI
# It runs the FastAPI app as a subprocess and bridges Lambda runtime to HTTP
lwa_layer_arn = (
    f"arn:aws:lambda:{aws_region}:753240598075:layer:LambdaAdapterLayerX86:26"
)

chat_stream_lambda = aws.lambda_.Function(
    f"{app_name}-chat-stream-{environment}",
    name=f"{app_name}-chat-stream-{environment}",
    role=lambda_role.arn,
    handler="run.sh",
    runtime="python3.12",
    timeout=90,
    memory_size=256,  # Actual usage: ~147MB
    layers=[lwa_layer_arn],
    code=pulumi.AssetArchive(
        {"placeholder.py": pulumi.StringAsset("# placeholder - deployed via CI")}
    ),
    environment=aws.lambda_.FunctionEnvironmentArgs(
        variables={
            # Pulumi is the single source of truth for Lambda env vars;
            # deploy.yml only ships code.
            "ENV_MANAGED_BY": "pulumi",
            "ENVIRONMENT": environment,
            "CHAT_TABLE_NAME": f"{app_name}-chat-{environment}",
            # Shared per-user daily limit with POST /api/v1/chat
            "CHAT_RATE_LIMIT_TABLE_NAME": chat_rate_limit_table.name,
            "RESULTS_BUCKET": "snow-tracker-pulumi-state-us-west-2",
            "AWS_REGION_NAME": aws_region,
            # Condition lookbacks must cover the cold refresh cycle
            "COLD_REFRESH_HOURS": cold_refresh_hours,
            # The stream rejects requests without a valid access token
            "JWT_SECRET_KEY": config.get_secret("jwtSecretKey") or "",
            "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",
            "AWS_LWA_INVOKE_MODE": "response_stream",
            "AWS_LWA_PORT": "8080",
            "AWS_LWA_READINESS_CHECK_PATH": "/",
            "PYTHONPATH": "/var/task",
        }
    ),
    tags=tags,
    opts=pulumi.ResourceOptions(depends_on=[lambda_role, chat_stream_log_group]),
)

chat_stream_url = aws.lambda_.FunctionUrl(
    f"{app_name}-chat-stream-url-{environment}",
    function_name=chat_stream_lambda.name,
    authorization_type="NONE",
    invoke_mode="RESPONSE_STREAM",
    cors=aws.lambda_.FunctionUrlCorsArgs(
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["Content-Type", "Authorization"],
        max_age=3600,
    ),
)

pulumi.export("chat_stream_url", chat_stream_url.function_url)
pulumi.export("chat_stream_lambda_name", chat_stream_lambda.name)

# Permissions for public access to chat stream Function URL
# Since Oct 2025, AWS requires both InvokeFunctionUrl AND InvokeFunction
chat_stream_url_permission = aws.lambda_.Permission(
    f"{app_name}-chat-stream-url-permission-{environment}",
    action="lambda:InvokeFunctionUrl",
    function=chat_stream_lambda.name,
    principal="*",
    function_url_auth_type="NONE",
)

chat_stream_invoke_permission = aws.lambda_.Permission(
    f"{app_name}-chat-stream-invoke-permission-{environment}",
    action="lambda:InvokeFunction",
    function=chat_stream_lambda.name,
    principal="*",
)

# Permission for API Gateway to invoke the API handler Lambda
api_handler_permission = aws.lambda_.Permission(
    f"{app_name}-api-handler-permission-{environment}",
    action="lambda:InvokeFunction",
    function=api_handler_lambda.name,
    principal="apigateway.amazonaws.com",
    source_arn=pulumi.Output.concat(api_gateway.execution_arn, "/*"),
)

# --- CORS: Gateway responses for 4XX/5XX errors ---
# This ensures that even API Gateway-generated errors (e.g., 403 for missing
# OPTIONS method) include CORS headers so browsers can read the error.
cors_4xx_response = aws.apigateway.Response(
    f"{app_name}-cors-4xx-response-{environment}",
    rest_api_id=api_gateway.id,
    response_type="DEFAULT_4XX",
    response_parameters={
        "gatewayresponse.header.Access-Control-Allow-Origin": "'*'",
        "gatewayresponse.header.Access-Control-Allow-Headers": "'Content-Type,Authorization'",
        "gatewayresponse.header.Access-Control-Allow-Methods": "'GET,POST,PUT,DELETE,OPTIONS'",
    },
)

cors_5xx_response = aws.apigateway.Response(
    f"{app_name}-cors-5xx-response-{environment}",
    rest_api_id=api_gateway.id,
    response_type="DEFAULT_5XX",
    response_parameters={
        "gatewayresponse.header.Access-Control-Allow-Origin": "'*'",
        "gatewayresponse.header.Access-Control-Allow-Headers": "'Content-Type,Authorization'",
        "gatewayresponse.header.Access-Control-Allow-Methods": "'GET,POST,PUT,DELETE,OPTIONS'",
    },
)


# --- CORS: Helper to add OPTIONS mock integration to a resource ---
def add_cors_options(resource_name: str, resource_id, rest_api_id):
    """Add an OPTIONS method with MOCK integration for CORS preflight."""
    method = aws.apigateway.Method(
        f"{app_name}-{resource_name}-options-method-{environment}",
        rest_api=rest_api_id,
        resource_id=resource_id,
        http_method="OPTIONS",
        authorization="NONE",
    )
    integration = aws.apigateway.Integration(
        f"{app_name}-{resource_name}-options-integration-{environment}",
        rest_api=rest_api_id,
        resource_id=resource_id,
        http_method=method.http_method,
        type="MOCK",
        request_templates={"application/json": '{"statusCode": 200}'},
    )
    method_response = aws.apigateway.MethodResponse(
        f"{app_name}-{resource_name}-options-method-response-{environment}",
        rest_api=rest_api_id,
        resource_id=resource_id,
        http_method=method.http_method,
        status_code="200",
        response_parameters={
            "method.response.header.Access-Control-Allow-Headers": True,
            "method.response.header.Access-Control-Allow-Methods": True,
            "method.response.header.Access-Control-Allow-Origin": True,
        },
        opts=pulumi.ResourceOptions(depends_on=[integration]),
    )
    integration_response = aws.apigateway.IntegrationResponse(
        f"{app_name}-{resource_name}-options-integration-response-{environment}",
        rest_api=rest_api_id,
        resource_id=resource_id,
        http_method=method.http_method,
        status_code="200",
        response_parameters={
            "method.response.header.Access-Control-Allow-Headers": "'Content-Type,Authorization'",
            "method.response.header.Access-Control-Allow-Methods": "'GET,POST,PUT,DELETE,OPTIONS'",
            "method.response.header.Access-Control-Allow-Origin": "'*'",
        },
        opts=pulumi.ResourceOptions(depends_on=[method_response]),
    )
    return method, integration, method_response, integration_response


# API v1 resource: /api
api_resource = aws.apigateway.Resource(
    f"{app_name}-api-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_gateway.root_resource_id,
    path_part="api",
)

# API v1 resource: /api/v1
api_v1_resource = aws.apigateway.Resource(
    f"{app_name}-api-v1-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_resource.id,
    path_part="v1",
)

# Regions resource: /api/v1/regions
regions_resource = aws.apigateway.Resource(
    f"{app_name}-regions-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="regions",
)

# GET /api/v1/regions
regions_method = aws.apigateway.Method(
    f"{app_name}-regions-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=regions_resource.id,
    http_method="GET",
    authorization="NONE",
)

regions_integration = aws.apigateway.Integration(
    f"{app_name}-regions-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=regions_resource.id,
    http_method=regions_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)
add_cors_options("regions", regions_resource.id, api_gateway.id)

# Resorts resource: /api/v1/resorts
resorts_resource = aws.apigateway.Resource(
    f"{app_name}-resorts-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="resorts",
)

# GET /api/v1/resorts
resorts_method = aws.apigateway.Method(
    f"{app_name}-resorts-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=resorts_resource.id,
    http_method="GET",
    authorization="NONE",
)

resorts_integration = aws.apigateway.Integration(
    f"{app_name}-resorts-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=resorts_resource.id,
    http_method=resorts_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)
add_cors_options("resorts", resorts_resource.id, api_gateway.id)

# Nearby resorts resource: /api/v1/resorts/nearby
nearby_resource = aws.apigateway.Resource(
    f"{app_name}-nearby-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resorts_resource.id,
    path_part="nearby",
)

# GET /api/v1/resorts/nearby
nearby_method = aws.apigateway.Method(
    f"{app_name}-nearby-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=nearby_resource.id,
    http_method="GET",
    authorization="NONE",
)

nearby_integration = aws.apigateway.Integration(
    f"{app_name}-nearby-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=nearby_resource.id,
    http_method=nearby_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)
add_cors_options("nearby", nearby_resource.id, api_gateway.id)

# Single resort resource: /api/v1/resorts/{resortId}
resort_resource = aws.apigateway.Resource(
    f"{app_name}-resort-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resorts_resource.id,
    path_part="{resortId}",
)

# GET /api/v1/resorts/{resortId}
resort_method = aws.apigateway.Method(
    f"{app_name}-resort-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_resource.id,
    http_method="GET",
    authorization="NONE",
)

resort_integration = aws.apigateway.Integration(
    f"{app_name}-resort-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_resource.id,
    http_method=resort_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Conditions resource: /api/v1/resorts/{resortId}/conditions
conditions_resource = aws.apigateway.Resource(
    f"{app_name}-conditions-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="conditions",
)

# GET /api/v1/resorts/{resortId}/conditions
conditions_method = aws.apigateway.Method(
    f"{app_name}-conditions-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=conditions_resource.id,
    http_method="GET",
    authorization="NONE",
)

conditions_integration = aws.apigateway.Integration(
    f"{app_name}-conditions-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=conditions_resource.id,
    http_method=conditions_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Conditions by elevation: /api/v1/resorts/{resortId}/conditions/{elevationLevel}
conditions_elevation_resource = aws.apigateway.Resource(
    f"{app_name}-conditions-elevation-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=conditions_resource.id,
    path_part="{elevationLevel}",
)

# GET /api/v1/resorts/{resortId}/conditions/{elevationLevel}
conditions_elevation_method = aws.apigateway.Method(
    f"{app_name}-conditions-elevation-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=conditions_elevation_resource.id,
    http_method="GET",
    authorization="NONE",
)

conditions_elevation_integration = aws.apigateway.Integration(
    f"{app_name}-conditions-elevation-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=conditions_elevation_resource.id,
    http_method=conditions_elevation_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Snow quality resource: /api/v1/resorts/{resortId}/snow-quality
resort_snow_quality_resource = aws.apigateway.Resource(
    f"{app_name}-resort-snow-quality-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="snow-quality",
)

# GET /api/v1/resorts/{resortId}/snow-quality
resort_snow_quality_method = aws.apigateway.Method(
    f"{app_name}-resort-snow-quality-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_snow_quality_resource.id,
    http_method="GET",
    authorization="NONE",
)

resort_snow_quality_integration = aws.apigateway.Integration(
    f"{app_name}-resort-snow-quality-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_snow_quality_resource.id,
    http_method=resort_snow_quality_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Ride report resource: /api/v1/resorts/{resortId}/ride-report
ride_report_resource = aws.apigateway.Resource(
    f"{app_name}-resort-ride-report-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="ride-report",
)

# GET /api/v1/resorts/{resortId}/ride-report
ride_report_method = aws.apigateway.Method(
    f"{app_name}-resort-ride-report-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=ride_report_resource.id,
    http_method="GET",
    authorization="NONE",
)

ride_report_integration = aws.apigateway.Integration(
    f"{app_name}-resort-ride-report-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=ride_report_resource.id,
    http_method=ride_report_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Events resource: /api/v1/resorts/{resortId}/events
events_resource = aws.apigateway.Resource(
    f"{app_name}-events-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="events",
)

# GET /api/v1/resorts/{resortId}/events
events_get_method = aws.apigateway.Method(
    f"{app_name}-events-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=events_resource.id,
    http_method="GET",
    authorization="NONE",
)

events_get_integration = aws.apigateway.Integration(
    f"{app_name}-events-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=events_resource.id,
    http_method=events_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# POST /api/v1/resorts/{resortId}/events
events_post_method = aws.apigateway.Method(
    f"{app_name}-events-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=events_resource.id,
    http_method="POST",
    authorization="NONE",
)

events_post_integration = aws.apigateway.Integration(
    f"{app_name}-events-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=events_resource.id,
    http_method=events_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Single event resource: /api/v1/resorts/{resortId}/events/{eventId}
event_resource = aws.apigateway.Resource(
    f"{app_name}-event-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=events_resource.id,
    path_part="{eventId}",
)

# DELETE /api/v1/resorts/{resortId}/events/{eventId}
event_delete_method = aws.apigateway.Method(
    f"{app_name}-event-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=event_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

event_delete_integration = aws.apigateway.Integration(
    f"{app_name}-event-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=event_resource.id,
    http_method=event_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Timeline resource: /api/v1/resorts/{resortId}/timeline
timeline_resource = aws.apigateway.Resource(
    f"{app_name}-timeline-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="timeline",
)

# GET /api/v1/resorts/{resortId}/timeline
timeline_method = aws.apigateway.Method(
    f"{app_name}-timeline-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=timeline_resource.id,
    http_method="GET",
    authorization="NONE",
)

timeline_integration = aws.apigateway.Integration(
    f"{app_name}-timeline-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=timeline_resource.id,
    http_method=timeline_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# History resource: /api/v1/resorts/{resortId}/history
history_resource = aws.apigateway.Resource(
    f"{app_name}-history-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="history",
)

# GET /api/v1/resorts/{resortId}/history
history_method = aws.apigateway.Method(
    f"{app_name}-history-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=history_resource.id,
    http_method="GET",
    authorization="NONE",
)

history_integration = aws.apigateway.Integration(
    f"{app_name}-history-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=history_resource.id,
    http_method=history_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Condition reports resource: /api/v1/resorts/{resortId}/condition-reports
condition_reports_resource = aws.apigateway.Resource(
    f"{app_name}-condition-reports-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_resource.id,
    path_part="condition-reports",
)

# GET /api/v1/resorts/{resortId}/condition-reports
condition_reports_get_method = aws.apigateway.Method(
    f"{app_name}-condition-reports-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_reports_resource.id,
    http_method="GET",
    authorization="NONE",
)

condition_reports_get_integration = aws.apigateway.Integration(
    f"{app_name}-condition-reports-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_reports_resource.id,
    http_method=condition_reports_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# POST /api/v1/resorts/{resortId}/condition-reports
condition_reports_post_method = aws.apigateway.Method(
    f"{app_name}-condition-reports-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_reports_resource.id,
    http_method="POST",
    authorization="NONE",
)

condition_reports_post_integration = aws.apigateway.Integration(
    f"{app_name}-condition-reports-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_reports_resource.id,
    http_method=condition_reports_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Single condition report resource: /api/v1/resorts/{resortId}/condition-reports/{reportId}
condition_report_resource = aws.apigateway.Resource(
    f"{app_name}-condition-report-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=condition_reports_resource.id,
    path_part="{reportId}",
)

# DELETE /api/v1/resorts/{resortId}/condition-reports/{reportId}
condition_report_delete_method = aws.apigateway.Method(
    f"{app_name}-condition-report-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_report_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

condition_report_delete_integration = aws.apigateway.Integration(
    f"{app_name}-condition-report-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=condition_report_resource.id,
    http_method=condition_report_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Batch conditions resource: /api/v1/conditions
batch_conditions_parent_resource = aws.apigateway.Resource(
    f"{app_name}-batch-conditions-parent-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="conditions",
)

# Batch conditions resource: /api/v1/conditions/batch
batch_conditions_resource = aws.apigateway.Resource(
    f"{app_name}-batch-conditions-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=batch_conditions_parent_resource.id,
    path_part="batch",
)

# GET /api/v1/conditions/batch
batch_conditions_method = aws.apigateway.Method(
    f"{app_name}-batch-conditions-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=batch_conditions_resource.id,
    http_method="GET",
    authorization="NONE",
)

batch_conditions_integration = aws.apigateway.Integration(
    f"{app_name}-batch-conditions-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=batch_conditions_resource.id,
    http_method=batch_conditions_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Snow quality batch resource: /api/v1/snow-quality
snow_quality_parent_resource = aws.apigateway.Resource(
    f"{app_name}-snow-quality-parent-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="snow-quality",
)

# Snow quality batch resource: /api/v1/snow-quality/batch
snow_quality_batch_resource = aws.apigateway.Resource(
    f"{app_name}-snow-quality-batch-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=snow_quality_parent_resource.id,
    path_part="batch",
)

# GET /api/v1/snow-quality/batch
snow_quality_batch_method = aws.apigateway.Method(
    f"{app_name}-snow-quality-batch-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=snow_quality_batch_resource.id,
    http_method="GET",
    authorization="NONE",
)

snow_quality_batch_integration = aws.apigateway.Integration(
    f"{app_name}-snow-quality-batch-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=snow_quality_batch_resource.id,
    http_method=snow_quality_batch_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Week strips resource: /api/v1/week-strips
week_strips_resource = aws.apigateway.Resource(
    f"{app_name}-week-strips-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="week-strips",
)

# GET /api/v1/week-strips
week_strips_method = aws.apigateway.Method(
    f"{app_name}-week-strips-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=week_strips_resource.id,
    http_method="GET",
    authorization="NONE",
)

week_strips_integration = aws.apigateway.Integration(
    f"{app_name}-week-strips-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=week_strips_resource.id,
    http_method=week_strips_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Recommendations resource: /api/v1/recommendations
recommendations_resource = aws.apigateway.Resource(
    f"{app_name}-recommendations-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="recommendations",
)

# GET /api/v1/recommendations
recommendations_method = aws.apigateway.Method(
    f"{app_name}-recommendations-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=recommendations_resource.id,
    http_method="GET",
    authorization="NONE",
)

recommendations_integration = aws.apigateway.Integration(
    f"{app_name}-recommendations-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=recommendations_resource.id,
    http_method=recommendations_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Recommendations best resource: /api/v1/recommendations/best
recommendations_best_resource = aws.apigateway.Resource(
    f"{app_name}-recommendations-best-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=recommendations_resource.id,
    path_part="best",
)

# GET /api/v1/recommendations/best
recommendations_best_method = aws.apigateway.Method(
    f"{app_name}-recommendations-best-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=recommendations_best_resource.id,
    http_method="GET",
    authorization="NONE",
)

recommendations_best_integration = aws.apigateway.Integration(
    f"{app_name}-recommendations-best-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=recommendations_best_resource.id,
    http_method=recommendations_best_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Rankings resource: /api/v1/rankings
rankings_resource = aws.apigateway.Resource(
    f"{app_name}-rankings-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="rankings",
)

# Weekend rankings resource: /api/v1/rankings/weekend ("Best this weekend")
rankings_weekend_resource = aws.apigateway.Resource(
    f"{app_name}-rankings-weekend-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=rankings_resource.id,
    path_part="weekend",
)

# GET /api/v1/rankings/weekend
rankings_weekend_method = aws.apigateway.Method(
    f"{app_name}-rankings-weekend-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=rankings_weekend_resource.id,
    http_method="GET",
    authorization="NONE",
)

rankings_weekend_integration = aws.apigateway.Integration(
    f"{app_name}-rankings-weekend-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=rankings_weekend_resource.id,
    http_method=rankings_weekend_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# User API Routes (preferences, device tokens, notification settings)
# =============================================================================

# User resource: /api/v1/user
user_resource = aws.apigateway.Resource(
    f"{app_name}-user-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="user",
)

# Preferences resource: /api/v1/user/preferences
user_preferences_resource = aws.apigateway.Resource(
    f"{app_name}-user-preferences-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=user_resource.id,
    path_part="preferences",
)

# GET /api/v1/user/preferences
user_preferences_get_method = aws.apigateway.Method(
    f"{app_name}-user-preferences-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_preferences_resource.id,
    http_method="GET",
    authorization="NONE",
)

user_preferences_get_integration = aws.apigateway.Integration(
    f"{app_name}-user-preferences-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_preferences_resource.id,
    http_method=user_preferences_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# PUT /api/v1/user/preferences
user_preferences_put_method = aws.apigateway.Method(
    f"{app_name}-user-preferences-put-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_preferences_resource.id,
    http_method="PUT",
    authorization="NONE",
)

user_preferences_put_integration = aws.apigateway.Integration(
    f"{app_name}-user-preferences-put-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_preferences_resource.id,
    http_method=user_preferences_put_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Device tokens resource: /api/v1/user/device-tokens
device_tokens_resource = aws.apigateway.Resource(
    f"{app_name}-device-tokens-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=user_resource.id,
    path_part="device-tokens",
)

# POST /api/v1/user/device-tokens
device_tokens_post_method = aws.apigateway.Method(
    f"{app_name}-device-tokens-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=device_tokens_resource.id,
    http_method="POST",
    authorization="NONE",
)

device_tokens_post_integration = aws.apigateway.Integration(
    f"{app_name}-device-tokens-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=device_tokens_resource.id,
    http_method=device_tokens_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# GET /api/v1/user/device-tokens
device_tokens_get_method = aws.apigateway.Method(
    f"{app_name}-device-tokens-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=device_tokens_resource.id,
    http_method="GET",
    authorization="NONE",
)

device_tokens_get_integration = aws.apigateway.Integration(
    f"{app_name}-device-tokens-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=device_tokens_resource.id,
    http_method=device_tokens_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Notification settings resource: /api/v1/user/notification-settings
notification_settings_resource = aws.apigateway.Resource(
    f"{app_name}-notification-settings-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=user_resource.id,
    path_part="notification-settings",
)

# GET /api/v1/user/notification-settings
notification_settings_get_method = aws.apigateway.Method(
    f"{app_name}-notification-settings-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_settings_resource.id,
    http_method="GET",
    authorization="NONE",
)

notification_settings_get_integration = aws.apigateway.Integration(
    f"{app_name}-notification-settings-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_settings_resource.id,
    http_method=notification_settings_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# PUT /api/v1/user/notification-settings
notification_settings_put_method = aws.apigateway.Method(
    f"{app_name}-notification-settings-put-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_settings_resource.id,
    http_method="PUT",
    authorization="NONE",
)

notification_settings_put_integration = aws.apigateway.Integration(
    f"{app_name}-notification-settings-put-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_settings_resource.id,
    http_method=notification_settings_put_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Resort notification settings: /api/v1/user/notification-settings/resorts
resort_notification_settings_resource = aws.apigateway.Resource(
    f"{app_name}-resort-notification-settings-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=notification_settings_resource.id,
    path_part="resorts",
)

# Single resort notification settings: /api/v1/user/notification-settings/resorts/{resortId}
resort_notification_setting_resource = aws.apigateway.Resource(
    f"{app_name}-resort-notification-setting-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=resort_notification_settings_resource.id,
    path_part="{resortId}",
)

# PUT /api/v1/user/notification-settings/resorts/{resortId}
resort_notification_setting_put_method = aws.apigateway.Method(
    f"{app_name}-resort-notification-setting-put-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_notification_setting_resource.id,
    http_method="PUT",
    authorization="NONE",
)

resort_notification_setting_put_integration = aws.apigateway.Integration(
    f"{app_name}-resort-notification-setting-put-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_notification_setting_resource.id,
    http_method=resort_notification_setting_put_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# DELETE /api/v1/user/notification-settings/resorts/{resortId}
resort_notification_setting_delete_method = aws.apigateway.Method(
    f"{app_name}-resort-notification-setting-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_notification_setting_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

resort_notification_setting_delete_integration = aws.apigateway.Integration(
    f"{app_name}-resort-notification-setting-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=resort_notification_setting_resource.id,
    http_method=resort_notification_setting_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# User condition reports: /api/v1/user/condition-reports
user_condition_reports_resource = aws.apigateway.Resource(
    f"{app_name}-user-condition-reports-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=user_resource.id,
    path_part="condition-reports",
)

# GET /api/v1/user/condition-reports
user_condition_reports_get_method = aws.apigateway.Method(
    f"{app_name}-user-condition-reports-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_condition_reports_resource.id,
    http_method="GET",
    authorization="NONE",
)

user_condition_reports_get_integration = aws.apigateway.Integration(
    f"{app_name}-user-condition-reports-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=user_condition_reports_resource.id,
    http_method=user_condition_reports_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Quality Explanations API Route
# =============================================================================

# Quality explanations resource: /api/v1/quality-explanations
quality_explanations_resource = aws.apigateway.Resource(
    f"{app_name}-quality-explanations-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="quality-explanations",
)

# GET /api/v1/quality-explanations
quality_explanations_method = aws.apigateway.Method(
    f"{app_name}-quality-explanations-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=quality_explanations_resource.id,
    http_method="GET",
    authorization="NONE",
)

quality_explanations_integration = aws.apigateway.Integration(
    f"{app_name}-quality-explanations-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=quality_explanations_resource.id,
    http_method=quality_explanations_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Auth API Routes
# =============================================================================

# Auth resource: /api/v1/auth
auth_resource = aws.apigateway.Resource(
    f"{app_name}-auth-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="auth",
)

# Apple auth resource: /api/v1/auth/apple
auth_apple_resource = aws.apigateway.Resource(
    f"{app_name}-auth-apple-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="apple",
)

# POST /api/v1/auth/apple
auth_apple_method = aws.apigateway.Method(
    f"{app_name}-auth-apple-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_apple_resource.id,
    http_method="POST",
    authorization="NONE",
)

auth_apple_integration = aws.apigateway.Integration(
    f"{app_name}-auth-apple-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_apple_resource.id,
    http_method=auth_apple_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Google auth resource: /api/v1/auth/google
auth_google_resource = aws.apigateway.Resource(
    f"{app_name}-auth-google-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="google",
)

# POST /api/v1/auth/google
auth_google_method = aws.apigateway.Method(
    f"{app_name}-auth-google-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_google_resource.id,
    http_method="POST",
    authorization="NONE",
)

auth_google_integration = aws.apigateway.Integration(
    f"{app_name}-auth-google-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_google_resource.id,
    http_method=auth_google_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Guest auth resource: /api/v1/auth/guest
auth_guest_resource = aws.apigateway.Resource(
    f"{app_name}-auth-guest-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="guest",
)

# POST /api/v1/auth/guest
auth_guest_method = aws.apigateway.Method(
    f"{app_name}-auth-guest-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_guest_resource.id,
    http_method="POST",
    authorization="NONE",
)

auth_guest_integration = aws.apigateway.Integration(
    f"{app_name}-auth-guest-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_guest_resource.id,
    http_method=auth_guest_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Refresh auth resource: /api/v1/auth/refresh
auth_refresh_resource = aws.apigateway.Resource(
    f"{app_name}-auth-refresh-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="refresh",
)

# POST /api/v1/auth/refresh
auth_refresh_method = aws.apigateway.Method(
    f"{app_name}-auth-refresh-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_refresh_resource.id,
    http_method="POST",
    authorization="NONE",
)

auth_refresh_integration = aws.apigateway.Integration(
    f"{app_name}-auth-refresh-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_refresh_resource.id,
    http_method=auth_refresh_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Me auth resource: /api/v1/auth/me
auth_me_resource = aws.apigateway.Resource(
    f"{app_name}-auth-me-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="me",
)

# GET /api/v1/auth/me
auth_me_method = aws.apigateway.Method(
    f"{app_name}-auth-me-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_me_resource.id,
    http_method="GET",
    authorization="NONE",
)

auth_me_integration = aws.apigateway.Integration(
    f"{app_name}-auth-me-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_me_resource.id,
    http_method=auth_me_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# DELETE /api/v1/auth/account
auth_account_resource = aws.apigateway.Resource(
    f"{app_name}-auth-account-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=auth_resource.id,
    path_part="account",
)

auth_account_delete_method = aws.apigateway.Method(
    f"{app_name}-auth-account-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_account_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

auth_account_delete_integration = aws.apigateway.Integration(
    f"{app_name}-auth-account-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=auth_account_resource.id,
    http_method=auth_account_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Trips API Routes
# =============================================================================

# Trips resource: /api/v1/trips
trips_resource = aws.apigateway.Resource(
    f"{app_name}-trips-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="trips",
)

# POST /api/v1/trips
trips_post_method = aws.apigateway.Method(
    f"{app_name}-trips-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trips_resource.id,
    http_method="POST",
    authorization="NONE",
)

trips_post_integration = aws.apigateway.Integration(
    f"{app_name}-trips-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trips_resource.id,
    http_method=trips_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# GET /api/v1/trips
trips_get_method = aws.apigateway.Method(
    f"{app_name}-trips-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trips_resource.id,
    http_method="GET",
    authorization="NONE",
)

trips_get_integration = aws.apigateway.Integration(
    f"{app_name}-trips-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trips_resource.id,
    http_method=trips_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Single trip resource: /api/v1/trips/{tripId}
trip_resource = aws.apigateway.Resource(
    f"{app_name}-trip-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=trips_resource.id,
    path_part="{tripId}",
)

# GET /api/v1/trips/{tripId}
trip_get_method = aws.apigateway.Method(
    f"{app_name}-trip-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method="GET",
    authorization="NONE",
)

trip_get_integration = aws.apigateway.Integration(
    f"{app_name}-trip-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method=trip_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# PUT /api/v1/trips/{tripId}
trip_put_method = aws.apigateway.Method(
    f"{app_name}-trip-put-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method="PUT",
    authorization="NONE",
)

trip_put_integration = aws.apigateway.Integration(
    f"{app_name}-trip-put-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method=trip_put_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# DELETE /api/v1/trips/{tripId}
trip_delete_method = aws.apigateway.Method(
    f"{app_name}-trip-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

trip_delete_integration = aws.apigateway.Integration(
    f"{app_name}-trip-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_resource.id,
    http_method=trip_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Refresh conditions resource: /api/v1/trips/{tripId}/refresh-conditions
trip_refresh_resource = aws.apigateway.Resource(
    f"{app_name}-trip-refresh-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=trip_resource.id,
    path_part="refresh-conditions",
)

# POST /api/v1/trips/{tripId}/refresh-conditions
trip_refresh_method = aws.apigateway.Method(
    f"{app_name}-trip-refresh-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_refresh_resource.id,
    http_method="POST",
    authorization="NONE",
)

trip_refresh_integration = aws.apigateway.Integration(
    f"{app_name}-trip-refresh-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_refresh_resource.id,
    http_method=trip_refresh_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Alerts resource: /api/v1/trips/{tripId}/alerts
trip_alerts_resource = aws.apigateway.Resource(
    f"{app_name}-trip-alerts-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=trip_resource.id,
    path_part="alerts",
)

# Read alerts resource: /api/v1/trips/{tripId}/alerts/read
trip_alerts_read_resource = aws.apigateway.Resource(
    f"{app_name}-trip-alerts-read-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=trip_alerts_resource.id,
    path_part="read",
)

# POST /api/v1/trips/{tripId}/alerts/read
trip_alerts_read_method = aws.apigateway.Method(
    f"{app_name}-trip-alerts-read-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_alerts_read_resource.id,
    http_method="POST",
    authorization="NONE",
)

trip_alerts_read_integration = aws.apigateway.Integration(
    f"{app_name}-trip-alerts-read-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=trip_alerts_read_resource.id,
    http_method=trip_alerts_read_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Feedback API Route
# =============================================================================

# Feedback resource: /api/v1/feedback
feedback_resource = aws.apigateway.Resource(
    f"{app_name}-feedback-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="feedback",
)

# POST /api/v1/feedback
feedback_post_method = aws.apigateway.Method(
    f"{app_name}-feedback-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=feedback_resource.id,
    http_method="POST",
    authorization="NONE",
)

feedback_post_integration = aws.apigateway.Integration(
    f"{app_name}-feedback-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=feedback_resource.id,
    http_method=feedback_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Chat API Routes
# =============================================================================

# Chat resource: /api/v1/chat
chat_resource = aws.apigateway.Resource(
    f"{app_name}-chat-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="chat",
)

# POST /api/v1/chat
chat_post_method = aws.apigateway.Method(
    f"{app_name}-chat-post-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_resource.id,
    http_method="POST",
    authorization="NONE",
)

chat_post_integration = aws.apigateway.Integration(
    f"{app_name}-chat-post-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_resource.id,
    http_method=chat_post_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Chat suggestions resource: /api/v1/chat/suggestions
chat_suggestions_resource = aws.apigateway.Resource(
    f"{app_name}-chat-suggestions-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=chat_resource.id,
    path_part="suggestions",
)

# GET /api/v1/chat/suggestions
chat_suggestions_get_method = aws.apigateway.Method(
    f"{app_name}-chat-suggestions-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_suggestions_resource.id,
    http_method="GET",
    authorization="NONE",
)

chat_suggestions_get_integration = aws.apigateway.Integration(
    f"{app_name}-chat-suggestions-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_suggestions_resource.id,
    http_method=chat_suggestions_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Chat conversations resource: /api/v1/chat/conversations
chat_conversations_resource = aws.apigateway.Resource(
    f"{app_name}-chat-conversations-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=chat_resource.id,
    path_part="conversations",
)

# GET /api/v1/chat/conversations
chat_conversations_get_method = aws.apigateway.Method(
    f"{app_name}-chat-conversations-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversations_resource.id,
    http_method="GET",
    authorization="NONE",
)

chat_conversations_get_integration = aws.apigateway.Integration(
    f"{app_name}-chat-conversations-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversations_resource.id,
    http_method=chat_conversations_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Single conversation resource: /api/v1/chat/conversations/{conversationId}
chat_conversation_resource = aws.apigateway.Resource(
    f"{app_name}-chat-conversation-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=chat_conversations_resource.id,
    path_part="{conversationId}",
)

# GET /api/v1/chat/conversations/{conversationId}
chat_conversation_get_method = aws.apigateway.Method(
    f"{app_name}-chat-conversation-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversation_resource.id,
    http_method="GET",
    authorization="NONE",
)

chat_conversation_get_integration = aws.apigateway.Integration(
    f"{app_name}-chat-conversation-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversation_resource.id,
    http_method=chat_conversation_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# DELETE /api/v1/chat/conversations/{conversationId}
chat_conversation_delete_method = aws.apigateway.Method(
    f"{app_name}-chat-conversation-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversation_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

chat_conversation_delete_integration = aws.apigateway.Integration(
    f"{app_name}-chat-conversation-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=chat_conversation_resource.id,
    http_method=chat_conversation_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Debug API Routes (for testing notifications)
# =============================================================================

# Debug resource: /api/v1/debug
debug_resource = aws.apigateway.Resource(
    f"{app_name}-debug-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="debug",
)

# Trigger notifications resource: /api/v1/debug/trigger-notifications
debug_trigger_notifications_resource = aws.apigateway.Resource(
    f"{app_name}-debug-trigger-notifications-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=debug_resource.id,
    path_part="trigger-notifications",
)

# POST /api/v1/debug/trigger-notifications
debug_trigger_notifications_method = aws.apigateway.Method(
    f"{app_name}-debug-trigger-notifications-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=debug_trigger_notifications_resource.id,
    http_method="POST",
    authorization="NONE",
)

debug_trigger_notifications_integration = aws.apigateway.Integration(
    f"{app_name}-debug-trigger-notifications-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=debug_trigger_notifications_resource.id,
    http_method=debug_trigger_notifications_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Test push notification resource: /api/v1/debug/test-push-notification
debug_test_push_resource = aws.apigateway.Resource(
    f"{app_name}-debug-test-push-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=debug_resource.id,
    path_part="test-push-notification",
)

# POST /api/v1/debug/test-push-notification
debug_test_push_method = aws.apigateway.Method(
    f"{app_name}-debug-test-push-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=debug_test_push_resource.id,
    http_method="POST",
    authorization="NONE",
)

debug_test_push_integration = aws.apigateway.Integration(
    f"{app_name}-debug-test-push-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=debug_test_push_resource.id,
    http_method=debug_test_push_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# =============================================================================
# Admin API Routes (for maintenance operations)
# =============================================================================

# Admin resource: /api/v1/admin
admin_resource = aws.apigateway.Resource(
    f"{app_name}-admin-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="admin",
)

# Backfill geohashes resource: /api/v1/admin/backfill-geohashes
admin_backfill_geohashes_resource = aws.apigateway.Resource(
    f"{app_name}-admin-backfill-geohashes-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=admin_resource.id,
    path_part="backfill-geohashes",
)

# POST /api/v1/admin/backfill-geohashes
admin_backfill_geohashes_method = aws.apigateway.Method(
    f"{app_name}-admin-backfill-geohashes-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=admin_backfill_geohashes_resource.id,
    http_method="POST",
    authorization="NONE",
)

admin_backfill_geohashes_integration = aws.apigateway.Integration(
    f"{app_name}-admin-backfill-geohashes-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=admin_backfill_geohashes_resource.id,
    http_method=admin_backfill_geohashes_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Notifications resource: /api/v1/notifications
notifications_resource = aws.apigateway.Resource(
    f"{app_name}-notifications-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=api_v1_resource.id,
    path_part="notifications",
)

# GET /api/v1/notifications
notifications_get_method = aws.apigateway.Method(
    f"{app_name}-notifications-get-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_resource.id,
    http_method="GET",
    authorization="NONE",
)

notifications_get_integration = aws.apigateway.Integration(
    f"{app_name}-notifications-get-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_resource.id,
    http_method=notifications_get_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# DELETE /api/v1/notifications (delete all)
notifications_delete_method = aws.apigateway.Method(
    f"{app_name}-notifications-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

notifications_delete_integration = aws.apigateway.Integration(
    f"{app_name}-notifications-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_resource.id,
    http_method=notifications_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Unread count resource: /api/v1/notifications/unread-count
notifications_unread_count_resource = aws.apigateway.Resource(
    f"{app_name}-notifications-unread-count-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=notifications_resource.id,
    path_part="unread-count",
)

# GET /api/v1/notifications/unread-count
notifications_unread_count_method = aws.apigateway.Method(
    f"{app_name}-notifications-unread-count-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_unread_count_resource.id,
    http_method="GET",
    authorization="NONE",
)

notifications_unread_count_integration = aws.apigateway.Integration(
    f"{app_name}-notifications-unread-count-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_unread_count_resource.id,
    http_method=notifications_unread_count_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Read all resource: /api/v1/notifications/read-all
notifications_read_all_resource = aws.apigateway.Resource(
    f"{app_name}-notifications-read-all-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=notifications_resource.id,
    path_part="read-all",
)

# POST /api/v1/notifications/read-all
notifications_read_all_method = aws.apigateway.Method(
    f"{app_name}-notifications-read-all-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_read_all_resource.id,
    http_method="POST",
    authorization="NONE",
)

notifications_read_all_integration = aws.apigateway.Integration(
    f"{app_name}-notifications-read-all-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notifications_read_all_resource.id,
    http_method=notifications_read_all_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Single notification resource: /api/v1/notifications/{notificationId}
notification_resource = aws.apigateway.Resource(
    f"{app_name}-notification-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=notifications_resource.id,
    path_part="{notificationId}",
)

# DELETE /api/v1/notifications/{notificationId}
notification_delete_method = aws.apigateway.Method(
    f"{app_name}-notification-delete-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_resource.id,
    http_method="DELETE",
    authorization="NONE",
)

notification_delete_integration = aws.apigateway.Integration(
    f"{app_name}-notification-delete-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_resource.id,
    http_method=notification_delete_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# Notification read resource: /api/v1/notifications/{notificationId}/read
notification_read_resource = aws.apigateway.Resource(
    f"{app_name}-notification-read-resource-{environment}",
    rest_api=api_gateway.id,
    parent_id=notification_resource.id,
    path_part="read",
)

# POST /api/v1/notifications/{notificationId}/read
notification_read_method = aws.apigateway.Method(
    f"{app_name}-notification-read-method-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_read_resource.id,
    http_method="POST",
    authorization="NONE",
)

notification_read_integration = aws.apigateway.Integration(
    f"{app_name}-notification-read-integration-{environment}",
    rest_api=api_gateway.id,
    resource_id=notification_read_resource.id,
    http_method=notification_read_method.http_method,
    integration_http_method="POST",
    type="AWS_PROXY",
    uri=api_handler_lambda.invoke_arn,
)

# --- CORS: Add OPTIONS to all API resources ---
# Required for browser CORS preflight requests (triggered by Content-Type or Authorization headers)
add_cors_options("resort", resort_resource.id, api_gateway.id)
add_cors_options("conditions", conditions_resource.id, api_gateway.id)
add_cors_options(
    "conditions-elevation", conditions_elevation_resource.id, api_gateway.id
)
add_cors_options("resort-snow-quality", resort_snow_quality_resource.id, api_gateway.id)
add_cors_options("resort-ride-report", ride_report_resource.id, api_gateway.id)
add_cors_options("events", events_resource.id, api_gateway.id)
add_cors_options("event", event_resource.id, api_gateway.id)
add_cors_options("timeline", timeline_resource.id, api_gateway.id)
add_cors_options("history", history_resource.id, api_gateway.id)
add_cors_options("condition-reports", condition_reports_resource.id, api_gateway.id)
add_cors_options("condition-report", condition_report_resource.id, api_gateway.id)
add_cors_options("batch-conditions", batch_conditions_resource.id, api_gateway.id)
add_cors_options("snow-quality-batch", snow_quality_batch_resource.id, api_gateway.id)
add_cors_options("week-strips", week_strips_resource.id, api_gateway.id)
add_cors_options("recommendations", recommendations_resource.id, api_gateway.id)
add_cors_options(
    "recommendations-best", recommendations_best_resource.id, api_gateway.id
)
add_cors_options("user-preferences", user_preferences_resource.id, api_gateway.id)
add_cors_options("device-tokens", device_tokens_resource.id, api_gateway.id)
add_cors_options(
    "notification-settings", notification_settings_resource.id, api_gateway.id
)
add_cors_options(
    "resort-notification-setting",
    resort_notification_setting_resource.id,
    api_gateway.id,
)
add_cors_options(
    "user-condition-reports", user_condition_reports_resource.id, api_gateway.id
)
add_cors_options(
    "quality-explanations", quality_explanations_resource.id, api_gateway.id
)
add_cors_options("auth-apple", auth_apple_resource.id, api_gateway.id)
add_cors_options("auth-google", auth_google_resource.id, api_gateway.id)
add_cors_options("auth-guest", auth_guest_resource.id, api_gateway.id)
add_cors_options("auth-refresh", auth_refresh_resource.id, api_gateway.id)
add_cors_options("auth-me", auth_me_resource.id, api_gateway.id)
add_cors_options("auth-account", auth_account_resource.id, api_gateway.id)
add_cors_options("trips", trips_resource.id, api_gateway.id)
add_cors_options("trip", trip_resource.id, api_gateway.id)
add_cors_options("trip-refresh", trip_refresh_resource.id, api_gateway.id)
add_cors_options("trip-alerts-read", trip_alerts_read_resource.id, api_gateway.id)
add_cors_options("feedback", feedback_resource.id, api_gateway.id)
add_cors_options("chat", chat_resource.id, api_gateway.id)
add_cors_options("chat-suggestions", chat_suggestions_resource.id, api_gateway.id)
add_cors_options("chat-conversations", chat_conversations_resource.id, api_gateway.id)
add_cors_options("chat-conversation", chat_conversation_resource.id, api_gateway.id)
add_cors_options("notifications", notifications_resource.id, api_gateway.id)
add_cors_options(
    "notifications-unread-count", notifications_unread_count_resource.id, api_gateway.id
)
add_cors_options(
    "notifications-read-all", notifications_read_all_resource.id, api_gateway.id
)
add_cors_options("notification", notification_resource.id, api_gateway.id)
add_cors_options("notification-read", notification_read_resource.id, api_gateway.id)

# API Gateway Deployment (depends on all integrations)
# Note: triggers parameter forces recreation when routes change
api_deployment = aws.apigateway.Deployment(
    f"{app_name}-api-deployment-{environment}",
    rest_api=api_gateway.id,
    stage_name=environment,
    triggers={
        # Force redeployment when any integration changes
        "redeployment": pulumi.Output.all(
            health_integration_response.id,
            regions_integration.id,
            resorts_integration.id,
            nearby_integration.id,
            resort_integration.id,
            conditions_integration.id,
            conditions_elevation_integration.id,
            timeline_integration.id,
            history_integration.id,
            condition_reports_get_integration.id,
            condition_reports_post_integration.id,
            condition_report_delete_integration.id,
            user_condition_reports_get_integration.id,
            events_get_integration.id,
            events_post_integration.id,
            event_delete_integration.id,
            batch_conditions_integration.id,
            resort_snow_quality_integration.id,
            snow_quality_batch_integration.id,
            ride_report_integration.id,
            week_strips_integration.id,
            quality_explanations_integration.id,
            recommendations_integration.id,
            recommendations_best_integration.id,
            rankings_weekend_integration.id,
            auth_apple_integration.id,
            auth_google_integration.id,
            auth_guest_integration.id,
            auth_refresh_integration.id,
            auth_me_integration.id,
            auth_account_delete_integration.id,
            trips_post_integration.id,
            trips_get_integration.id,
            trip_get_integration.id,
            trip_put_integration.id,
            trip_delete_integration.id,
            trip_refresh_integration.id,
            trip_alerts_read_integration.id,
            user_preferences_get_integration.id,
            user_preferences_put_integration.id,
            device_tokens_post_integration.id,
            device_tokens_get_integration.id,
            notification_settings_get_integration.id,
            notification_settings_put_integration.id,
            resort_notification_setting_put_integration.id,
            resort_notification_setting_delete_integration.id,
            feedback_post_integration.id,
            chat_post_integration.id,
            chat_suggestions_get_integration.id,
            chat_conversations_get_integration.id,
            chat_conversation_get_integration.id,
            chat_conversation_delete_integration.id,
            debug_trigger_notifications_integration.id,
            debug_test_push_integration.id,
            admin_backfill_geohashes_integration.id,
            notifications_get_integration.id,
            notifications_delete_integration.id,
            notifications_unread_count_integration.id,
            notifications_read_all_integration.id,
            notification_read_integration.id,
            notification_delete_integration.id,
        ).apply(lambda ids: ",".join(ids)),
    },
    opts=pulumi.ResourceOptions(
        depends_on=[
            health_integration_response,
            regions_integration,
            resorts_integration,
            nearby_integration,
            resort_integration,
            conditions_integration,
            conditions_elevation_integration,
            timeline_integration,
            history_integration,
            condition_reports_get_integration,
            condition_reports_post_integration,
            condition_report_delete_integration,
            user_condition_reports_get_integration,
            events_get_integration,
            events_post_integration,
            event_delete_integration,
            batch_conditions_integration,
            resort_snow_quality_integration,
            snow_quality_batch_integration,
            quality_explanations_integration,
            recommendations_integration,
            recommendations_best_integration,
            rankings_weekend_integration,
            auth_apple_integration,
            auth_google_integration,
            auth_guest_integration,
            auth_refresh_integration,
            auth_me_integration,
            auth_account_delete_integration,
            trips_post_integration,
            trips_get_integration,
            trip_get_integration,
            trip_put_integration,
            trip_delete_integration,
            trip_refresh_integration,
            trip_alerts_read_integration,
            user_preferences_get_integration,
            user_preferences_put_integration,
            device_tokens_post_integration,
            device_tokens_get_integration,
            notification_settings_get_integration,
            notification_settings_put_integration,
            resort_notification_setting_put_integration,
            resort_notification_setting_delete_integration,
            feedback_post_integration,
            chat_post_integration,
            chat_suggestions_get_integration,
            chat_conversations_get_integration,
            chat_conversation_get_integration,
            chat_conversation_delete_integration,
            debug_trigger_notifications_integration,
            debug_test_push_integration,
            admin_backfill_geohashes_integration,
            notifications_get_integration,
            notifications_delete_integration,
            notifications_unread_count_integration,
            notifications_read_all_integration,
            notification_read_integration,
            notification_delete_integration,
        ]
    ),
)

# Per-method throttling on the chat POST.
# Native API Gateway throttling — no extra monthly fee. Acts as a hard
# stage-level cap so even a runaway client can't sustain >2 req/s on
# chat, complementing the per-user 100/24h in-code limit.
chat_throttle = aws.apigateway.MethodSettings(
    f"{app_name}-chat-throttle-{environment}",
    rest_api=api_gateway.id,
    stage_name=environment,
    method_path="api/v1/chat/POST",
    settings=aws.apigateway.MethodSettingsSettingsArgs(
        throttling_rate_limit=2.0,    # steady req/sec
        throttling_burst_limit=5,     # short-term burst
        metrics_enabled=True,
    ),
    opts=pulumi.ResourceOptions(depends_on=[api_deployment]),
)

# Stage-level fallback throttling on everything else (generous).
api_default_throttle = aws.apigateway.MethodSettings(
    f"{app_name}-api-default-throttle-{environment}",
    rest_api=api_gateway.id,
    stage_name=environment,
    method_path="*/*",
    settings=aws.apigateway.MethodSettingsSettingsArgs(
        throttling_rate_limit=20.0,
        throttling_burst_limit=50,
        metrics_enabled=True,
    ),
    opts=pulumi.ResourceOptions(depends_on=[api_deployment]),
)

# NOTE: The "Monthly-50USD-Bedrock-Stop" budget is managed manually in the
# AWS console — already filtered to Bedrock-only services (Amazon Bedrock +
# the per-model line items) so it doesn't fire on unrelated spend, and the
# auto-action attaches the DenyBedrock policy at 100% of actual. Not
# Pulumi-managed because importing the existing resource into state is
# more friction than it's worth for a single budget.

# Cognito User Pool for authentication
user_pool = aws.cognito.UserPool(
    f"{app_name}-user-pool-{environment}",
    name=f"{app_name}-users-{environment}",
    auto_verified_attributes=["email"],
    password_policy={
        "minimum_length": 8,
        "require_lowercase": True,
        "require_numbers": True,
        "require_symbols": False,
        "require_uppercase": True,
    },
    username_attributes=["email"],
    tags=tags,
)

user_pool_client = aws.cognito.UserPoolClient(
    f"{app_name}-user-pool-client-{environment}",
    name=f"{app_name}-client-{environment}",
    user_pool_id=user_pool.id,
    generate_secret=False,
    explicit_auth_flows=["ADMIN_NO_SRP_AUTH", "USER_PASSWORD_AUTH"],
)

# API Gateway Monitoring (CloudWatch dashboards and alarms)
api_monitoring = create_api_gateway_monitoring(
    app_name=app_name, environment=environment, api_gateway_id=api_gateway.id, tags=tags
)

# Amazon Managed Grafana - single workspace for all environments (~$9/month per editor)
# Created only during staging deployment to avoid duplicate resources
monitoring_stack = create_monitoring_stack(
    app_name=app_name,
    environment=environment,
    tags=tags,
    create_grafana=(environment == "staging"),
)

# =============================================================================
# Custom Domain (powderchaserapp.com) - All Environments
# =============================================================================

# Domain was registered via Route53 in the [personal] account
# All environments use subdomains:
#   prod:    api.powderchaserapp.com
#   staging: staging.api.powderchaserapp.com
#   dev:     dev.api.powderchaserapp.com
enable_custom_domain = True
domain_name = "powderchaserapp.com"

# API subdomain varies by environment
if environment == "prod":
    api_subdomain = f"api.{domain_name}"
else:
    api_subdomain = f"{environment}.api.{domain_name}"

# Get the hosted zone (created automatically by Route53 domain registration)
hosted_zone = None
certificate = None
cert_validation = None
api_domain = None
website_distribution = None

if enable_custom_domain:
    # Get the hosted zone for the domain
    hosted_zone = aws.route53.get_zone(name=domain_name)

    # CloudFront certificate (for main website) - prod only
    # Must be in us-east-1 for CloudFront
    us_east_1 = aws.Provider("us-east-1", region="us-east-1")

    if environment == "prod":
        certificate = aws.acm.Certificate(
            f"{app_name}-certificate-{environment}",
            domain_name=domain_name,
            subject_alternative_names=[f"*.{domain_name}"],
            validation_method="DNS",
            tags=tags,
            opts=pulumi.ResourceOptions(provider=us_east_1),
        )

        # DNS validation record for wildcard cert
        # Note: ACM uses the same DNS record for both main domain and wildcard
        # so we only need to create one record (not two)
        # allow_overwrite handles cases where the record already exists
        cert_validation_record = aws.route53.Record(
            f"{app_name}-cert-validation-{environment}",
            zone_id=hosted_zone.zone_id,
            name=certificate.domain_validation_options[0].resource_record_name,
            type=certificate.domain_validation_options[0].resource_record_type,
            records=[certificate.domain_validation_options[0].resource_record_value],
            ttl=300,
            allow_overwrite=True,
            opts=pulumi.ResourceOptions(provider=us_east_1),
        )

        # Wait for certificate validation
        cert_validation = aws.acm.CertificateValidation(
            f"{app_name}-cert-validation-{environment}",
            certificate_arn=certificate.arn,
            validation_record_fqdns=[cert_validation_record.fqdn],
            opts=pulumi.ResourceOptions(provider=us_east_1),
        )

# =============================================================================
# Marketing Website (powderchaserapp.com) - S3 + CloudFront
# =============================================================================

# S3 bucket for website static files
website_bucket = aws.s3.BucketV2(
    f"{app_name}-website-{environment}",
    bucket=f"{app_name}-website-{environment}-{caller_identity.account_id}",
    tags=tags,
)

# Block public access - settings depend on environment
# Prod: fully blocked (CloudFront uses OAC)
# Non-prod: allow public bucket policy for static JSON API access
website_bucket_public_access_block = aws.s3.BucketPublicAccessBlock(
    f"{app_name}-website-pab-{environment}",
    bucket=website_bucket.id,
    block_public_acls=True,
    block_public_policy=(environment == "prod"),  # Allow public policy for non-prod
    ignore_public_acls=True,
    restrict_public_buckets=(
        environment == "prod"
    ),  # Allow public buckets for non-prod
)

# Website bucket configuration (for S3 website hosting fallback)
website_bucket_website = aws.s3.BucketWebsiteConfigurationV2(
    f"{app_name}-website-config-{environment}",
    bucket=website_bucket.id,
    index_document=aws.s3.BucketWebsiteConfigurationV2IndexDocumentArgs(
        suffix="index.html",
    ),
    error_document=aws.s3.BucketWebsiteConfigurationV2ErrorDocumentArgs(
        key="index.html",  # SPA fallback
    ),
)

# CloudFront Origin Access Control
website_oac = aws.cloudfront.OriginAccessControl(
    f"{app_name}-website-oac-{environment}",
    name=f"{app_name}-website-oac-{environment}",
    origin_access_control_origin_type="s3",
    signing_behavior="always",
    signing_protocol="sigv4",
)

# Website with CloudFront - prod only (powderchaserapp.com)
if environment == "prod" and cert_validation:
    # CloudFront distribution for marketing website with custom domain
    website_distribution = aws.cloudfront.Distribution(
        f"{app_name}-website-cdn-{environment}",
        enabled=True,
        is_ipv6_enabled=True,
        default_root_object="index.html",
        aliases=[domain_name],
        origins=[
            aws.cloudfront.DistributionOriginArgs(
                domain_name=website_bucket.bucket_regional_domain_name,
                origin_id="S3Origin",
                origin_access_control_id=website_oac.id,
            ),
        ],
        default_cache_behavior=aws.cloudfront.DistributionDefaultCacheBehaviorArgs(
            allowed_methods=["GET", "HEAD", "OPTIONS"],
            cached_methods=["GET", "HEAD"],
            target_origin_id="S3Origin",
            viewer_protocol_policy="redirect-to-https",
            compress=True,
            forwarded_values=aws.cloudfront.DistributionDefaultCacheBehaviorForwardedValuesArgs(
                query_string=False,
                cookies=aws.cloudfront.DistributionDefaultCacheBehaviorForwardedValuesCookiesArgs(
                    forward="none",
                ),
            ),
            min_ttl=0,
            default_ttl=86400,
            max_ttl=31536000,
        ),
        custom_error_responses=[
            # SPA routing - return index.html for 404s
            aws.cloudfront.DistributionCustomErrorResponseArgs(
                error_code=404,
                response_code=200,
                response_page_path="/index.html",
            ),
            aws.cloudfront.DistributionCustomErrorResponseArgs(
                error_code=403,
                response_code=200,
                response_page_path="/index.html",
            ),
        ],
        restrictions=aws.cloudfront.DistributionRestrictionsArgs(
            geo_restriction=aws.cloudfront.DistributionRestrictionsGeoRestrictionArgs(
                restriction_type="none",
            ),
        ),
        viewer_certificate=aws.cloudfront.DistributionViewerCertificateArgs(
            acm_certificate_arn=cert_validation.certificate_arn,
            ssl_support_method="sni-only",
            minimum_protocol_version="TLSv1.2_2021",
        ),
        tags=tags,
    )

    # S3 bucket policy to allow CloudFront access
    website_bucket_policy = aws.s3.BucketPolicy(
        f"{app_name}-website-policy-{environment}",
        bucket=website_bucket.id,
        policy=pulumi.Output.all(website_bucket.arn, website_distribution.arn).apply(
            lambda args: f"""{{
                "Version": "2012-10-17",
                "Statement": [{{
                    "Sid": "AllowCloudFrontServicePrincipal",
                    "Effect": "Allow",
                    "Principal": {{"Service": "cloudfront.amazonaws.com"}},
                    "Action": "s3:GetObject",
                    "Resource": "{args[0]}/*",
                    "Condition": {{"StringEquals": {{"AWS:SourceArn": "{args[1]}"}}}}
                }}]
            }}"""
        ),
    )

    # Route53 record for website (powderchaserapp.com -> CloudFront)
    website_dns_record = aws.route53.Record(
        f"{app_name}-website-dns-{environment}",
        zone_id=hosted_zone.zone_id,
        name=domain_name,
        type="A",
        aliases=[
            aws.route53.RecordAliasArgs(
                name=website_distribution.domain_name,
                zone_id=website_distribution.hosted_zone_id,
                evaluate_target_health=False,
            )
        ],
    )
else:
    # Non-prod: bucket policy allows public read access to the data/ folder
    # This enables direct S3 website endpoint access for static JSON API
    website_bucket_policy = aws.s3.BucketPolicy(
        f"{app_name}-website-policy-{environment}",
        bucket=website_bucket.id,
        policy=website_bucket.arn.apply(
            lambda arn: f"""{{
                "Version": "2012-10-17",
                "Statement": [{{
                    "Sid": "AllowPublicReadData",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": "{arn}/data/*"
                }}]
            }}"""
        ),
        opts=pulumi.ResourceOptions(depends_on=[website_bucket_public_access_block]),
    )

# =============================================================================
# Web App (app.powderchaserapp.com) - S3 + CloudFront — prod only
# React SPA served via CloudFront with the same wildcard certificate
# =============================================================================

webapp_distribution = None

if environment == "prod" and cert_validation:
    app_subdomain = f"app.{domain_name}"

    # S3 bucket for web app
    webapp_bucket = aws.s3.BucketV2(
        f"{app_name}-webapp-{environment}",
        bucket=f"{app_name}-webapp-{environment}-{caller_identity.account_id}",
        tags=tags,
    )

    webapp_bucket_pab = aws.s3.BucketPublicAccessBlock(
        f"{app_name}-webapp-pab-{environment}",
        bucket=webapp_bucket.id,
        block_public_acls=True,
        block_public_policy=True,
        ignore_public_acls=True,
        restrict_public_buckets=True,
    )

    # OAC for CloudFront → S3
    webapp_oac = aws.cloudfront.OriginAccessControl(
        f"{app_name}-webapp-oac-{environment}",
        name=f"{app_name}-webapp-oac-{environment}",
        origin_access_control_origin_type="s3",
        signing_behavior="always",
        signing_protocol="sigv4",
    )

    # CloudFront distribution for web app
    webapp_distribution = aws.cloudfront.Distribution(
        f"{app_name}-webapp-cdn-{environment}",
        enabled=True,
        is_ipv6_enabled=True,
        default_root_object="index.html",
        aliases=[app_subdomain],
        origins=[
            aws.cloudfront.DistributionOriginArgs(
                domain_name=webapp_bucket.bucket_regional_domain_name,
                origin_id="S3Origin",
                origin_access_control_id=webapp_oac.id,
            ),
        ],
        default_cache_behavior=aws.cloudfront.DistributionDefaultCacheBehaviorArgs(
            allowed_methods=["GET", "HEAD", "OPTIONS"],
            cached_methods=["GET", "HEAD"],
            target_origin_id="S3Origin",
            viewer_protocol_policy="redirect-to-https",
            compress=True,
            forwarded_values=aws.cloudfront.DistributionDefaultCacheBehaviorForwardedValuesArgs(
                query_string=False,
                cookies=aws.cloudfront.DistributionDefaultCacheBehaviorForwardedValuesCookiesArgs(
                    forward="none",
                ),
            ),
            min_ttl=0,
            default_ttl=86400,
            max_ttl=31536000,
        ),
        custom_error_responses=[
            # SPA routing — return index.html for 404s and 403s
            aws.cloudfront.DistributionCustomErrorResponseArgs(
                error_code=404,
                response_code=200,
                response_page_path="/index.html",
            ),
            aws.cloudfront.DistributionCustomErrorResponseArgs(
                error_code=403,
                response_code=200,
                response_page_path="/index.html",
            ),
        ],
        restrictions=aws.cloudfront.DistributionRestrictionsArgs(
            geo_restriction=aws.cloudfront.DistributionRestrictionsGeoRestrictionArgs(
                restriction_type="none",
            ),
        ),
        viewer_certificate=aws.cloudfront.DistributionViewerCertificateArgs(
            acm_certificate_arn=cert_validation.certificate_arn,
            ssl_support_method="sni-only",
            minimum_protocol_version="TLSv1.2_2021",
        ),
        tags=tags,
    )

    # Bucket policy for CloudFront OAC access
    webapp_bucket_policy = aws.s3.BucketPolicy(
        f"{app_name}-webapp-policy-{environment}",
        bucket=webapp_bucket.id,
        policy=pulumi.Output.all(webapp_bucket.arn, webapp_distribution.arn).apply(
            lambda args: f"""{{
                "Version": "2012-10-17",
                "Statement": [{{
                    "Sid": "AllowCloudFrontServicePrincipal",
                    "Effect": "Allow",
                    "Principal": {{"Service": "cloudfront.amazonaws.com"}},
                    "Action": "s3:GetObject",
                    "Resource": "{args[0]}/*",
                    "Condition": {{"StringEquals": {{"AWS:SourceArn": "{args[1]}"}}}}
                }}]
            }}"""
        ),
    )

    # Route53 A record for app.powderchaserapp.com → CloudFront
    webapp_dns_record = aws.route53.Record(
        f"{app_name}-webapp-dns-{environment}",
        zone_id=hosted_zone.zone_id,
        name=app_subdomain,
        type="A",
        aliases=[
            aws.route53.RecordAliasArgs(
                name=webapp_distribution.domain_name,
                zone_id=webapp_distribution.hosted_zone_id,
                evaluate_target_health=False,
            )
        ],
    )

    pulumi.export("webapp_bucket_name", webapp_bucket.bucket)
    pulumi.export("webapp_url", f"https://{app_subdomain}")
    pulumi.export("webapp_cloudfront_distribution_id", webapp_distribution.id)

# =============================================================================
# API Custom Domain (all environments)
# - prod:    api.powderchaserapp.com
# - staging: staging.api.powderchaserapp.com
# - dev:     dev.api.powderchaserapp.com
# =============================================================================

if enable_custom_domain:
    # Get the hosted zone for the domain
    if hosted_zone is None:
        hosted_zone = aws.route53.get_zone(name=domain_name)

    # API Gateway custom domain requires regional certificate (us-west-2)
    api_regional_cert = aws.acm.Certificate(
        f"{app_name}-api-certificate-{environment}",
        domain_name=api_subdomain,
        validation_method="DNS",
        tags=tags,
    )

    api_cert_validation_record = aws.route53.Record(
        f"{app_name}-api-cert-validation-{environment}",
        zone_id=hosted_zone.zone_id,
        name=api_regional_cert.domain_validation_options[0].resource_record_name,
        type=api_regional_cert.domain_validation_options[0].resource_record_type,
        records=[api_regional_cert.domain_validation_options[0].resource_record_value],
        ttl=300,
        allow_overwrite=True,
    )

    api_cert_validation = aws.acm.CertificateValidation(
        f"{app_name}-api-cert-validation-wait-{environment}",
        certificate_arn=api_regional_cert.arn,
        validation_record_fqdns=[api_cert_validation_record.fqdn],
    )

    # API Gateway custom domain
    api_domain = aws.apigateway.DomainName(
        f"{app_name}-api-domain-{environment}",
        domain_name=api_subdomain,
        regional_certificate_arn=api_cert_validation.certificate_arn,
        endpoint_configuration=aws.apigateway.DomainNameEndpointConfigurationArgs(
            types="REGIONAL",
        ),
        tags=tags,
    )

    # API Gateway base path mapping
    api_mapping = aws.apigateway.BasePathMapping(
        f"{app_name}-api-mapping-{environment}",
        rest_api=api_gateway.id,
        stage_name=api_deployment.stage_name,
        domain_name=api_domain.domain_name,
    )

    # Route53 record for API
    api_dns_record = aws.route53.Record(
        f"{app_name}-api-dns-{environment}",
        zone_id=hosted_zone.zone_id,
        name=api_subdomain,
        type="A",
        aliases=[
            aws.route53.RecordAliasArgs(
                name=api_domain.regional_domain_name,
                zone_id=api_domain.regional_zone_id,
                evaluate_target_health=False,
            )
        ],
    )

# Exports
pulumi.export("pulumi_state_bucket", pulumi_state_bucket.bucket)
pulumi.export("resorts_table_name", resorts_table.name)
pulumi.export("weather_conditions_table_name", weather_conditions_table.name)
pulumi.export("user_preferences_table_name", user_preferences_table.name)
pulumi.export("feedback_table_name", feedback_table.name)
pulumi.export("device_tokens_table_name", device_tokens_table.name)
pulumi.export("resort_events_table_name", resort_events_table.name)
pulumi.export("snow_summary_table_name", snow_summary_table.name)
pulumi.export("chat_table_name", chat_table.name)
pulumi.export("chat_rate_limit_table_name", chat_rate_limit_table.name)
pulumi.export("condition_reports_table_name", condition_reports_table.name)
pulumi.export("daily_history_table_name", daily_history_table.name)
pulumi.export("notifications_table_name", notifications_table.name)
pulumi.export("lambda_role_arn", lambda_role.arn)
pulumi.export("api_gateway_id", api_gateway.id)
pulumi.export("api_gateway_url", api_deployment.invoke_url)
# Email subscription for resort updates (only in prod)
if environment == "prod":
    resort_updates_subscription = aws.sns.TopicSubscription(
        f"{app_name}-resort-updates-email-{environment}",
        topic=resort_updates_topic.arn,
        protocol="email",
        endpoint="wouterdevriendt@gmail.com",
    )

# =============================================================================
# SES Email Forwarding (support@powderchaserapp.com -> Gmail)
# =============================================================================
# Only set up in prod to avoid duplicate MX records
if environment == "prod" and hosted_zone is not None:
    forward_to_email = "wouterdevriendt@gmail.com"

    # SES Domain Identity - verify the domain for sending/receiving
    ses_domain_identity = aws.ses.DomainIdentity(
        f"{app_name}-ses-domain",
        domain=domain_name,
    )

    # DKIM for email authentication
    ses_domain_dkim = aws.ses.DomainDkim(
        f"{app_name}-ses-dkim",
        domain=ses_domain_identity.domain,
    )

    # Route53 DKIM records (3 CNAME records for DKIM verification)
    ses_dkim_records = []
    for i in range(3):
        record = aws.route53.Record(
            f"{app_name}-ses-dkim-record-{i}",
            zone_id=hosted_zone.zone_id,
            name=ses_domain_dkim.dkim_tokens[i].apply(
                lambda t: f"{t}._domainkey.{domain_name}"
            ),
            type="CNAME",
            ttl=300,
            records=[
                ses_domain_dkim.dkim_tokens[i].apply(
                    lambda t: f"{t}.dkim.amazonses.com"
                )
            ],
        )
        ses_dkim_records.append(record)

    # MX record for receiving emails via SES
    ses_mx_record = aws.route53.Record(
        f"{app_name}-ses-mx-record",
        zone_id=hosted_zone.zone_id,
        name=domain_name,
        type="MX",
        ttl=300,
        records=["10 inbound-smtp.us-west-2.amazonaws.com"],
    )

    # SPF record for sending authentication
    ses_spf_record = aws.route53.Record(
        f"{app_name}-ses-spf-record",
        zone_id=hosted_zone.zone_id,
        name=domain_name,
        type="TXT",
        ttl=300,
        records=["v=spf1 include:amazonses.com ~all"],
    )

    # S3 bucket to store incoming emails temporarily
    ses_email_bucket = aws.s3.BucketV2(
        f"{app_name}-ses-emails",
        bucket=f"{app_name}-ses-emails-{aws_region}",
        tags=tags,
    )

    # Lifecycle rule to delete old emails after 7 days
    ses_email_bucket_lifecycle = aws.s3.BucketLifecycleConfigurationV2(
        f"{app_name}-ses-emails-lifecycle",
        bucket=ses_email_bucket.id,
        rules=[
            aws.s3.BucketLifecycleConfigurationV2RuleArgs(
                id="delete-old-emails",
                status="Enabled",
                expiration=aws.s3.BucketLifecycleConfigurationV2RuleExpirationArgs(
                    days=7,
                ),
            )
        ],
    )

    # S3 bucket policy to allow SES to write emails
    ses_email_bucket_policy = aws.s3.BucketPolicy(
        f"{app_name}-ses-emails-policy",
        bucket=ses_email_bucket.id,
        policy=pulumi.Output.all(ses_email_bucket.arn).apply(
            lambda args: f"""{{
                "Version": "2012-10-17",
                "Statement": [
                    {{
                        "Sid": "AllowSESPuts",
                        "Effect": "Allow",
                        "Principal": {{
                            "Service": "ses.amazonaws.com"
                        }},
                        "Action": "s3:PutObject",
                        "Resource": "{args[0]}/*",
                        "Condition": {{
                            "StringEquals": {{
                                "AWS:SourceAccount": "{aws.get_caller_identity().account_id}"
                            }}
                        }}
                    }}
                ]
            }}"""
        ),
    )

    # Lambda function to forward emails
    email_forwarder_role = aws.iam.Role(
        f"{app_name}-email-forwarder-role",
        assume_role_policy="""{
            "Version": "2012-10-17",
            "Statement": [{
                "Action": "sts:AssumeRole",
                "Principal": {
                    "Service": "lambda.amazonaws.com"
                },
                "Effect": "Allow"
            }]
        }""",
        tags=tags,
    )

    # Policy for email forwarder Lambda
    email_forwarder_policy = aws.iam.RolePolicy(
        f"{app_name}-email-forwarder-policy",
        role=email_forwarder_role.id,
        policy=pulumi.Output.all(ses_email_bucket.arn).apply(
            lambda args: f"""{{
                "Version": "2012-10-17",
                "Statement": [
                    {{
                        "Effect": "Allow",
                        "Action": [
                            "logs:CreateLogGroup",
                            "logs:CreateLogStream",
                            "logs:PutLogEvents"
                        ],
                        "Resource": "arn:aws:logs:*:*:*"
                    }},
                    {{
                        "Effect": "Allow",
                        "Action": ["s3:GetObject"],
                        "Resource": "{args[0]}/*"
                    }},
                    {{
                        "Effect": "Allow",
                        "Action": ["ses:SendRawEmail"],
                        "Resource": "*"
                    }}
                ]
            }}"""
        ),
    )

    # Email forwarder Lambda code
    email_forwarder_code = f'''
import boto3
import email
import os
import re

def handler(event, context):
    """Forward incoming SES emails to Gmail."""
    s3 = boto3.client("s3")
    ses = boto3.client("ses", region_name="{aws_region}")

    forward_to = os.environ["FORWARD_TO"]
    sender_domain = os.environ["SENDER_DOMAIN"]

    for record in event.get("Records", []):
        # Get email from S3
        bucket = record["s3"]["bucket"]["name"]
        key = record["s3"]["object"]["key"]

        response = s3.get_object(Bucket=bucket, Key=key)
        raw_email = response["Body"].read()

        # Parse email
        msg = email.message_from_bytes(raw_email)
        original_from = msg.get("From", "unknown")
        original_to = msg.get("To", "")
        subject = msg.get("Subject", "(no subject)")

        # Create forwarded email
        # Replace From with our domain (required by SES)
        # Put original sender in Reply-To
        del msg["From"]
        del msg["Return-Path"]
        del msg["DKIM-Signature"]

        msg["From"] = f"support@{{sender_domain}}"
        msg["Reply-To"] = original_from
        msg["X-Original-From"] = original_from
        msg["X-Original-To"] = original_to

        # Prefix subject with [Fwd]
        del msg["Subject"]
        msg["Subject"] = f"[Fwd] {{subject}}"

        # Send via SES
        ses.send_raw_email(
            Source=f"support@{{sender_domain}}",
            Destinations=[forward_to],
            RawMessage={{"Data": msg.as_bytes()}}
        )

        print(f"Forwarded email from {{original_from}} to {{forward_to}}")

    return {{"status": "ok"}}
'''

    # Create Lambda function for email forwarding
    email_forwarder_lambda = aws.lambda_.Function(
        f"{app_name}-email-forwarder",
        role=email_forwarder_role.arn,
        runtime="python3.11",
        handler="index.handler",
        timeout=30,
        memory_size=256,
        code=pulumi.AssetArchive(
            {"index.py": pulumi.StringAsset(email_forwarder_code)}
        ),
        environment=aws.lambda_.FunctionEnvironmentArgs(
            variables={
                "FORWARD_TO": forward_to_email,
                "SENDER_DOMAIN": domain_name,
            }
        ),
        tags=tags,
    )

    # Allow S3 to invoke Lambda
    email_forwarder_s3_permission = aws.lambda_.Permission(
        f"{app_name}-email-forwarder-s3-permission",
        action="lambda:InvokeFunction",
        function=email_forwarder_lambda.name,
        principal="s3.amazonaws.com",
        source_arn=ses_email_bucket.arn,
    )

    # S3 notification to trigger Lambda when new email arrives
    ses_email_bucket_notification = aws.s3.BucketNotification(
        f"{app_name}-ses-emails-notification",
        bucket=ses_email_bucket.id,
        lambda_functions=[
            aws.s3.BucketNotificationLambdaFunctionArgs(
                lambda_function_arn=email_forwarder_lambda.arn,
                events=["s3:ObjectCreated:*"],
            )
        ],
        opts=pulumi.ResourceOptions(depends_on=[email_forwarder_s3_permission]),
    )

    # SES Receipt Rule Set (active rule set for receiving emails)
    ses_rule_set = aws.ses.ReceiptRuleSet(
        f"{app_name}-ses-rule-set",
        rule_set_name=f"{app_name}-email-rules",
    )

    # Activate the rule set
    ses_active_rule_set = aws.ses.ActiveReceiptRuleSet(
        f"{app_name}-ses-active-rule-set",
        rule_set_name=ses_rule_set.rule_set_name,
    )

    # SES Receipt Rule - save emails to S3 (which triggers Lambda)
    ses_receipt_rule = aws.ses.ReceiptRule(
        f"{app_name}-ses-receipt-rule",
        rule_set_name=ses_rule_set.rule_set_name,
        name="forward-to-gmail",
        enabled=True,
        scan_enabled=True,
        recipients=[f"support@{domain_name}"],
        s3_actions=[
            aws.ses.ReceiptRuleS3ActionArgs(
                bucket_name=ses_email_bucket.bucket,
                position=1,
            )
        ],
        opts=pulumi.ResourceOptions(
            depends_on=[ses_active_rule_set, ses_email_bucket_policy]
        ),
    )

    # SMTP credentials for sending FROM Gmail as support@powderchaserapp.com
    ses_smtp_user = aws.iam.User(
        f"{app_name}-ses-smtp-user",
        name=f"{app_name}-ses-smtp",
        tags=tags,
    )

    ses_smtp_policy = aws.iam.UserPolicy(
        f"{app_name}-ses-smtp-policy",
        user=ses_smtp_user.name,
        policy="""{
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": "ses:SendRawEmail",
                "Resource": "*"
            }]
        }""",
    )

    ses_smtp_access_key = aws.iam.AccessKey(
        f"{app_name}-ses-smtp-access-key",
        user=ses_smtp_user.name,
    )

    # Export SES email setup info
    pulumi.export("ses_smtp_server", "email-smtp.us-west-2.amazonaws.com")
    pulumi.export("ses_smtp_port", "587")
    pulumi.export("ses_smtp_username", ses_smtp_access_key.id)
    pulumi.export("ses_smtp_password", ses_smtp_access_key.ses_smtp_password_v4)
    pulumi.export("support_email", f"support@{domain_name}")
    pulumi.export(
        "gmail_send_as_instructions",
        pulumi.Output.concat(
            "To send from Gmail as support@powderchaserapp.com:\n",
            "1. Gmail Settings -> Accounts -> 'Send mail as' -> Add another email\n",
            "2. Email: support@powderchaserapp.com\n",
            "3. SMTP Server: email-smtp.us-west-2.amazonaws.com\n",
            "4. Port: 587, TLS: Yes\n",
            "5. Username: ",
            ses_smtp_access_key.id,
            "\n",
            "6. Password: (see ses_smtp_password output)\n",
        ),
    )

pulumi.export("user_pool_id", user_pool.id)
pulumi.export("user_pool_client_id", user_pool_client.id)
pulumi.export("region", aws_region)
pulumi.export("environment", environment)
pulumi.export("weather_processor_lambda_name", weather_processor_lambda.name)
pulumi.export("weather_worker_lambda_name", weather_worker_lambda.name)
pulumi.export("weather_schedule_rule_name", weather_schedule_rule.name)
pulumi.export("scraper_orchestrator_lambda_name", scraper_orchestrator_lambda.name)
pulumi.export("scraper_worker_lambda_name", scraper_worker_lambda.name)
pulumi.export(
    "scraper_results_processor_lambda_name", scraper_results_processor_lambda.name
)
pulumi.export("version_consolidator_lambda_name", version_consolidator_lambda.name)
pulumi.export("scraper_schedule_rule_name", scraper_schedule_rule.name)
pulumi.export("api_handler_lambda_name", api_handler_lambda.name)
pulumi.export("notification_processor_lambda_name", notification_processor_lambda.name)
pulumi.export("notification_schedule_rule_name", notification_schedule_rule.name)
pulumi.export("weekly_digest_schedule_rule_name", weekly_digest_schedule_rule.name)
pulumi.export("static_json_lambda_name", static_json_lambda.name)
pulumi.export("static_json_schedule_rule_name", static_json_schedule_rule.name)
pulumi.export("snowforecast_prefetch_lambda_name", snowforecast_prefetch_lambda.name)
pulumi.export("season_dates_refresh_lambda_name", season_dates_refresh_lambda.name)
pulumi.export(
    "snowforecast_prefetch_schedule_rule_name",
    snowforecast_prefetch_schedule_rule.name,
)
if apns_platform_app:
    pulumi.export("apns_platform_app_arn", apns_platform_app.arn)
else:
    pulumi.export("apns_platform_app_arn", "not-configured")
pulumi.export("resort_updates_topic_arn", resort_updates_topic.arn)
pulumi.export("new_resorts_topic_arn", new_resorts_topic.arn)

# Monitoring exports
pulumi.export("cloudwatch_dashboard_name", api_monitoring["dashboard"].dashboard_name)
pulumi.export("alarm_topic_arn", api_monitoring["alarm_topic"].arn)

# Managed Grafana exports (created by staging, monitors all environments)
if "grafana_workspace" in monitoring_stack:
    pulumi.export("grafana_workspace_id", monitoring_stack["grafana_workspace"].id)
    pulumi.export(
        "grafana_workspace_endpoint", monitoring_stack["grafana_workspace"].endpoint
    )
    pulumi.export(
        "grafana_access_instructions",
        pulumi.Output.concat(
            "To access Amazon Managed Grafana:\n",
            "1. Navigate to the Grafana workspace endpoint in your browser\n",
            "2. Sign in using AWS SSO (IAM Identity Center)\n",
            "3. CloudWatch data source is pre-configured\n",
            "Note: You must configure AWS SSO users/groups with Grafana permissions",
        ),
    )

# Website and API exports
pulumi.export("website_bucket_name", website_bucket.bucket)

# API custom URL (all environments have subdomains)
if enable_custom_domain:
    pulumi.export("api_url_custom", f"https://{api_subdomain}")

# Website URL and CloudFront (prod only)
if environment == "prod" and website_distribution:
    pulumi.export("website_url", f"https://{domain_name}")
    pulumi.export("cloudfront_distribution_id", website_distribution.id)
    # Static JSON API URLs (served via CloudFront)
    pulumi.export("static_api_resorts_url", f"https://{domain_name}/data/resorts.json")
    pulumi.export(
        "static_api_snow_quality_url", f"https://{domain_name}/data/snow-quality.json"
    )
else:
    pulumi.export("website_url", website_bucket_website.website_endpoint)
    # Static JSON API URLs (served via S3 website endpoint)
    pulumi.export(
        "static_api_resorts_url",
        pulumi.Output.concat(
            "http://", website_bucket_website.website_endpoint, "/data/resorts.json"
        ),
    )
    pulumi.export(
        "static_api_snow_quality_url",
        pulumi.Output.concat(
            "http://",
            website_bucket_website.website_endpoint,
            "/data/snow-quality.json",
        ),
    )
