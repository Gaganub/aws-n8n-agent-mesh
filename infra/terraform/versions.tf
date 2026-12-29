terraform {
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  # Remote state is deliberately NOT configured here: no bucket, key, region or
  # account ID is committed (see docs/DEPLOY_AWS.md for the one-time bootstrap).
  # Uncomment and fill in with your own values after creating the bucket:
  #
  # backend "s3" {
  #   bucket       = "REPLACE-ME-terraform-state"
  #   key          = "aws-n8n-agent-mesh/terraform.tfstate"
  #   region       = "REPLACE-ME"
  #   encrypt      = true
  #   use_lockfile = true
  # }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = local.tags
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  name = "${var.project}-${var.environment}"
  azs  = slice(data.aws_availability_zones.available.names, 0, var.az_count)

  tags = {
    Project     = var.project
    Environment = var.environment
    ManagedBy   = "terraform"
    Repository  = "aws-n8n-agent-mesh"
  }
}
