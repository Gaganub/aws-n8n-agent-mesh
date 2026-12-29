# ECS Fargate worker + ALB.
#
# The container gets exactly the environment it needs. Secrets are injected by
# ARN reference from SSM, so no secret value ever enters Terraform state or a
# task definition history visible to readers.

resource "aws_ecr_repository" "worker" {
  name                 = "${local.name}-worker"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = { Name = "${local.name}-worker" }
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/${local.name}-worker"
  retention_in_days = var.log_retention_days

  tags = { Name = "${local.name}-worker" }
}

resource "aws_ecs_cluster" "main" {
  name = "${local.name}-cluster"

  setting {
    name  = "containerInsights"
    value = var.enable_container_insights ? "enabled" : "disabled"
  }

  tags = { Name = "${local.name}-cluster" }
}

resource "aws_iam_role" "execution" {
  name = "${local.name}-task-execution"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  tags = { Name = "${local.name}-task-execution" }
}

resource "aws_iam_role_policy_attachment" "execution_managed" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

locals {
  secret_parameter_arns = compact([
    var.gemini_api_key_parameter_arn,
    var.openai_api_key_parameter_arn,
    var.ops_api_token_parameter_arn,
  ])
}

resource "aws_iam_role_policy" "execution_ssm" {
  count = length(local.secret_parameter_arns) > 0 ? 1 : 0

  name = "${local.name}-execution-ssm"
  role = aws_iam_role.execution.id

  # Scoped to the parameters actually referenced below, not "*". The whole
  # statement is omitted when no parameter ARN is supplied, because IAM rejects
  # an empty Resource list.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ssm:GetParameters", "ssm:GetParameter"]
      Resource = local.secret_parameter_arns
    }]
  })
}

resource "aws_iam_role" "task" {
  name = "${local.name}-task"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  tags = { Name = "${local.name}-task" }
}

resource "aws_lb" "main" {
  name               = "${local.name}-alb"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [aws_security_group.alb.id]
  subnets            = aws_subnet.public[*].id

  tags = { Name = "${local.name}-alb" }
}

resource "aws_lb_target_group" "worker" {
  name        = "${local.name}-tg"
  port        = 8000
  protocol    = "HTTP"
  vpc_id      = aws_vpc.main.id
  target_type = "ip"

  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  tags = { Name = "${local.name}-tg" }
}

# One listener on port 80. With a certificate it redirects to HTTPS; without
# one it forwards, which DEPLOY_AWS.md marks as demo-only.
resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"

  dynamic "default_action" {
    for_each = var.certificate_arn == "" ? [1] : []

    content {
      type             = "forward"
      target_group_arn = aws_lb_target_group.worker.arn
    }
  }

  dynamic "default_action" {
    for_each = var.certificate_arn == "" ? [] : [1]

    content {
      type = "redirect"

      redirect {
        port        = "443"
        protocol    = "HTTPS"
        status_code = "HTTP_301"
      }
    }
  }
}

resource "aws_lb_listener" "https" {
  count = var.certificate_arn == "" ? 0 : 1

  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.worker.arn
  }
}

locals {
  container_environment = [
    { name = "PORT", value = "8000" },
    { name = "REDIS_URL", value = "redis://${aws_elasticache_cluster.main.cache_nodes[0].address}:6379/0" },
    { name = "LLM_MODE", value = var.llm_mode },
    { name = "ALLOW_MEMORY_FALLBACK", value = "true" },
    { name = "DEDUPE_FAIL_MODE", value = "open" },
    { name = "IDEMPOTENCY_TTL_SECONDS", value = "604800" },
    { name = "IDEMPOTENCY_LEASE_SECONDS", value = "60" },
    { name = "WORKER_THREADS", value = tostring(var.worker_threads) },
    { name = "MAX_REQUEST_BYTES", value = "262144" },
    { name = "METRICS_ENABLED", value = "true" },
    { name = "DLQ_PATH", value = "/data/dlq.jsonl" },
    { name = "LOG_LEVEL", value = "INFO" },
  ]

  container_secrets = concat(
    var.gemini_api_key_parameter_arn == "" ? [] : [
      { name = "GEMINI_API_KEY", valueFrom = var.gemini_api_key_parameter_arn }
    ],
    var.openai_api_key_parameter_arn == "" ? [] : [
      { name = "OPENAI_API_KEY", valueFrom = var.openai_api_key_parameter_arn }
    ],
    var.ops_api_token_parameter_arn == "" ? [] : [
      { name = "OPS_API_TOKEN", valueFrom = var.ops_api_token_parameter_arn }
    ],
  )
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = tostring(var.task_cpu)
  memory                   = tostring(var.task_memory)
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn

  container_definitions = jsonencode([
    {
      name      = "worker"
      image     = var.image
      essential = true

      portMappings = [{
        containerPort = 8000
        protocol      = "tcp"
      }]

      environment = local.container_environment
      secrets     = local.container_secrets

      readonlyRootFilesystem = true

      linuxParameters = {
        initProcessEnabled = true
        capabilities       = { drop = ["ALL"] }
      }

      healthCheck = {
        command     = ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)\" || exit 1"]
        interval    = 15
        timeout     = 5
        retries     = 3
        startPeriod = 20
      }

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.worker.name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "worker"
        }
      }

      # The dead-letter queue needs a writable mount even though the image's
      # rootfs is read-only. EFS/EFS-AP is the production path; the demo uses an
      # ephemeral volume that survives a task restart, not a task replacement.
      mountPoints = [{
        sourceVolume  = "data"
        containerPath = "/data"
        readOnly      = false
      }]
    }
  ])

  volume {
    name = "data"
  }

  tags = { Name = "${local.name}-worker" }
}

resource "aws_ecs_service" "worker" {
  name            = "${local.name}-worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.desired_count
  launch_type     = "FARGATE"

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.worker.arn
    container_name   = "worker"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  health_check_grace_period_seconds = 30

  depends_on = [aws_lb_listener.http, aws_lb_listener.https]

  tags = { Name = "${local.name}-worker" }
}
