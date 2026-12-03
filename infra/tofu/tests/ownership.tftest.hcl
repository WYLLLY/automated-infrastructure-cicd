mock_provider "docker" {}

variables {
  docker_host = "unix:///var/run/docker.sock"
  state_key   = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
}

run "dev_resources" {
  command = plan
  variables {
    project = "p11-0123456789ab-dev"
  }
  assert {
    condition     = docker_network.back.internal && docker_network.back.name == "p11-0123456789ab-dev-back"
    error_message = "The backend network must be isolated and dev-scoped."
  }
  assert {
    condition     = docker_network.edge.name == "p11-0123456789ab-dev-edge" && docker_volume.postgres.name == "p11-0123456789ab-dev-postgres"
    error_message = "Edge and volume must be dev-scoped and separate."
  }
  assert {
    condition     = docker_network.ops.internal && docker_network.ops.name == "p11-0123456789ab-dev-ops"
    error_message = "Operations must use a separate internal bridge."
  }

}

run "staging_resources" {
  command = plan
  variables {
    project = "p11-0123456789ab-staging"
  }
  assert {
    condition     = length(setintersection(toset([docker_network.back.name, docker_network.edge.name, docker_volume.postgres.name]), toset(["p11-0123456789ab-dev-back", "p11-0123456789ab-dev-edge", "p11-0123456789ab-dev-postgres"]))) == 0
    error_message = "Staging must share no named resource with dev."
  }
}

run "prod_sim_resources" {
  command = plan
  variables {
    project = "p11-0123456789ab-prod-sim"
  }
  assert {
    condition     = docker_network.back.internal && docker_network.edge.name == "p11-0123456789ab-prod-sim-edge" && docker_volume.postgres.name == "p11-0123456789ab-prod-sim-postgres"
    error_message = "Production simulation must have isolated, dedicated resources."
  }
}
