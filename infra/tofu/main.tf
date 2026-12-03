terraform {
  required_version = "~> 1.10.8"

  required_providers {
    docker = {
      source  = "kreuzwerker/docker"
      version = "4.7.0"
    }
  }

  backend "local" {}

  encryption {
    key_provider "pbkdf2" "local" {
      passphrase = var.state_key
    }

    method "aes_gcm" "local" {
      keys = key_provider.pbkdf2.local
    }

    state {
      method   = method.aes_gcm.local
      enforced = true
    }

    plan {
      method   = method.aes_gcm.local
      enforced = true
    }
  }
}

variable "docker_host" {
  type = string
  validation {
    condition     = startswith(var.docker_host, "unix:///") && !strcontains(var.docker_host, "..")
    error_message = "Use an explicit local Unix socket."
  }
}

variable "project" {
  type = string
  validation {
    condition     = can(regex("^p11-(m1-check-)?[0-9a-f]{12}-(dev|staging|prod-sim)$", var.project))
    error_message = "The project must be a scoped Project 11 environment."
  }
}

variable "state_key" {
  type      = string
  sensitive = true
  validation {
    condition     = can(regex("^[a-f0-9]{64}$", var.state_key))
    error_message = "A generated per-environment 32-byte key is required."
  }
}

provider "docker" {
  host = var.docker_host
}

resource "docker_network" "back" {
  name       = "${var.project}-back"
  internal   = true
  attachable = false
}

resource "docker_network" "edge" {
  name = "${var.project}-edge"
  # The host connects only to the loopback publication on this bridge.
  # The edge has no membership in the internal PostgreSQL/Redis network.
  internal   = false
  attachable = false
}

resource "docker_volume" "postgres" {
  name   = "${var.project}-postgres"
  driver = "local"
}

resource "docker_network" "ops" {
  name       = "${var.project}-ops"
  internal   = true
  attachable = false
}
