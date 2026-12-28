variable "aws_region" {
  description = "AWS region for every resource."
  type        = string
  default     = "eu-west-1"
}

variable "project" {
  description = "Short project name used as a resource prefix."
  type        = string
  default     = "agent-mesh"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,20}$", var.project))
    error_message = "project must be 3-21 lowercase alphanumeric or dash characters."
  }
}

variable "environment" {
  description = "Deployment environment (dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "az_count" {
  description = "Availability zones to spread subnets across (2 keeps NAT cost down)."
  type        = number
  default     = 2

  validation {
    condition     = var.az_count >= 1 && var.az_count <= 3
    error_message = "az_count must be between 1 and 3."
  }
}

variable "vpc_cidr" {
  description = "CIDR for the VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "image" {
  description = "Worker container image (ECR URI with tag or digest). No default: pass it explicitly."
  type        = string

  validation {
    condition     = can(regex("@sha256:[a-f0-9]{64}$", var.image)) || can(regex(":[A-Za-z0-9._-]+$", var.image))
    error_message = "image must be a full URI pinned by tag or digest."
  }
}

variable "task_cpu" {
  description = "Fargate task CPU units (256 = 0.25 vCPU)."
  type        = number
  default     = 1024
}

variable "task_memory" {
  description = "Fargate task memory in MiB."
  type        = number
  default     = 2048
}

variable "desired_count" {
  description = "Number of worker tasks."
  type        = number
  default     = 2
}

variable "worker_threads" {
  description = "AnyIO threadpool ceiling inside each task (see ADR-0005)."
  type        = number
  default     = 80
}

variable "log_retention_days" {
  description = "CloudWatch retention for worker logs."
  type        = number
  default     = 14
}

variable "redis_node_type" {
  description = "ElastiCache node type for the dedupe/DLQ-adjacent cache."
  type        = string
  default     = "cache.t4g.micro"
}

variable "enable_nat_gateway" {
  description = "Allow private tasks to reach Gemini/OpenAI. Disable only if you provide VPC endpoints or a proxy."
  type        = bool
  default     = true
}

variable "enable_container_insights" {
  description = "ECS Container Insights (adds CloudWatch cost)."
  type        = bool
  default     = false
}

variable "gemini_api_key_parameter_arn" {
  description = "Existing SSM SecureString parameter ARN holding GEMINI_API_KEY (empty = not injected)."
  type        = string
  default     = ""
}

variable "openai_api_key_parameter_arn" {
  description = "Existing SSM SecureString parameter ARN holding OPENAI_API_KEY (empty = not injected)."
  type        = string
  default     = ""
}

variable "ops_api_token_parameter_arn" {
  description = "Existing SSM SecureString parameter ARN holding OPS_API_TOKEN (strongly recommended)."
  type        = string
  default     = ""
}

variable "llm_mode" {
  description = "LLM_MODE for the worker: auto, replay, gemini or openai."
  type        = string
  default     = "auto"

  validation {
    condition     = contains(["auto", "replay", "gemini", "openai"], var.llm_mode)
    error_message = "llm_mode must be one of auto, replay, gemini, openai."
  }
}

variable "github_repository" {
  description = "owner/repo allowed to assume the deploy role via OIDC."
  type        = string
}

variable "github_branch" {
  description = "Branch allowed to assume the deploy role."
  type        = string
  default     = "main"
}

variable "create_oidc_provider" {
  description = "Create the GitHub OIDC provider (set false if the account already has one)."
  type        = bool
  default     = true
}

variable "certificate_arn" {
  description = "ACM certificate ARN for HTTPS. Empty = HTTP listener only (not for production)."
  type        = string
  default     = ""
}
