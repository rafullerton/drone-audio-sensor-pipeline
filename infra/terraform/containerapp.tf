# Container Apps environment + the ingest service.
#
# Container Apps is the Cloud Run analog: serverless containers, scale-to-N,
# HTTPS ingress with managed certs, KEDA autoscaling. The ingest scales on HTTP
# concurrency and reaches Redis over TLS using the URL secret.
#
# NOTE: first apply uses the public placeholder image so the environment stands
# up. Build + push the real image, then redeploy:
#   az acr build -r <acr> -t ingest:v1 ../../ingest
#   az containerapp update -g <rg> -n drone-audio-ingest \
#     --image <acr>.azurecr.us/ingest@sha256:<digest>

resource "azurerm_container_app_environment" "env" {
  name                       = "drone-audio-env"
  resource_group_name        = data.azurerm_resource_group.rg.name
  location                   = local.compute_location
  log_analytics_workspace_id = azurerm_log_analytics_workspace.law.id
  tags                       = var.tags
}

resource "azurerm_container_app" "ingest" {
  name                         = "drone-audio-ingest"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }

  # ACR pull: managed identity when AcrPull is granted; admin-cred fallback
  # otherwise. grant_acr_pull=false leaves the identity without AcrPull, which
  # hangs revision provisioning (InProgress forever) — ACR has admin_enabled.
  dynamic "registry" {
    for_each = var.grant_acr_pull ? [1] : []
    content {
      server   = azurerm_container_registry.acr.login_server
      identity = azurerm_user_assigned_identity.ingest.id
    }
  }
  dynamic "registry" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      server               = azurerm_container_registry.acr.login_server
      username             = azurerm_container_registry.acr.admin_username
      password_secret_name = "acr-password"
    }
  }

  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  # Only when a token is set — Azure rejects an empty-valued secret. Empty token
  # means the ingest auth check is disabled (dev), so no secret/env is needed.
  dynamic "secret" {
    for_each = var.ingest_auth_token != "" ? [1] : []
    content {
      name  = "ingest-auth-token"
      value = var.ingest_auth_token
    }
  }
  # Device-signing ("Barrel Proof") secrets — the IoT-cutover auth plane.
  #   ingest-auth-tokens : JSON {token: owner} per-device/gateway bearer tokens
  #                        (GRANITE phones, ARGOS-SH* Shaw gateway, GOV-* feeder).
  #   azure-signing-key  : EC P-256 PEM Rickhouse signs config/status/rotate with.
  # Pass at apply (sourced from Key Vault out-of-band); empty -> block omitted.
  dynamic "secret" {
    for_each = var.ingest_auth_tokens != "" ? [1] : []
    content {
      name  = "ingest-auth-tokens"
      value = var.ingest_auth_tokens
    }
  }
  dynamic "secret" {
    for_each = var.azure_signing_key_pem != "" ? [1] : []
    content {
      name  = "azure-signing-key"
      value = var.azure_signing_key_pem
    }
  }
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.ingest_min_replicas
    max_replicas = var.ingest_max_replicas

    container {
      name   = "ingest"
      image  = var.ingest_image
      cpu    = var.ingest_cpu
      memory = var.ingest_memory

      env {
        name        = "INGEST_REDIS_URL"
        secret_name = "redis-url"
      }
      dynamic "env" {
        for_each = var.ingest_auth_token != "" ? [1] : []
        content {
          name        = "INGEST_AUTH_TOKEN"
          secret_name = "ingest-auth-token"
        }
      }
      # Write straight to the fan-out stream the detector/resampler/archiver read.
      # The voice gate (voice_filter) is now a PARALLEL consumer of audio_bursts,
      # not an in-line relay, so there is no pre-filter stream anymore (see
      # ast_filter.tf).
      env {
        name  = "INGEST_REDIS_STREAM"
        value = "audio_bursts"
      }
      # audio_bursts MAXLEN. Every producer XADDs with its own maxlen and the
      # LOWEST one wins the trim, so ingest + simulator must agree
      # (SIM_REDIS_MAXLEN in simulator.tf).
      env {
        name  = "INGEST_REDIS_MAXLEN"
        value = tostring(var.ingest_redis_maxlen)
      }

      # ── Device-signing ("Barrel Proof") plane — the IoT-cutover auth/mgmt env.
      # Previously managed out-of-band via `az containerapp update`; landed here so
      # `terraform apply` (which REPLACES the env list) doesn't drop it. Values
      # mirror the live revision; the two secrets are passed at apply.
      env {
        name        = "INGEST_AUTH_TOKENS"
        secret_name = "ingest-auth-tokens"
      }
      env {
        name  = "INGEST_COSMOS_ENDPOINT"
        value = var.ingest_cosmos_endpoint
      }
      env {
        name  = "INGEST_MANAGED_IDENTITY_CLIENT_ID"
        value = var.ingest_managed_identity_client_id
      }
      # Verify signatures (stamp signature_verified); REQUIRE is global-enforce and
      # stays off — enforcement is PER-ORIGIN via ENFORCE_SIGNED_PREFIXES so the
      # signed phone fleet (GRANITE-) must sign while ARGOS-SH* feeders use tokens.
      env {
        name  = "INGEST_VERIFY_SIGNATURE"
        value = "1"
      }
      env {
        name  = "INGEST_REQUIRE_SIGNATURE"
        value = "0"
      }
      env {
        name  = "INGEST_ENFORCE_SIGNED_PREFIXES"
        value = var.ingest_enforce_signed_prefixes
      }
      env {
        name  = "INGEST_ENROLLMENT_ENABLED"
        value = "1"
      }
      env {
        name        = "INGEST_AZURE_SIGNING_KEY_PEM"
        secret_name = "azure-signing-key"
      }
      env {
        name  = "INGEST_KEY_TTL_S"
        value = tostring(var.ingest_key_ttl_s)
      }
      # Server-authoritative device -> {site, origin}; a captured phone sends neither.
      env {
        name  = "INGEST_DEVICE_MAP"
        value = var.ingest_device_map
      }

      # Probes hit the real ingest's /healthz + /readyz. The public placeholder
      # image doesn't serve them, so a readiness probe there never passes and
      # the revision stays unhealthy — gate probes off until the real image is
      # deployed (set ingest_enable_probes=true alongside ingest_image).
      dynamic "liveness_probe" {
        for_each = var.ingest_enable_probes ? [1] : []
        content {
          transport = "HTTP"
          port      = 8080
          path      = "/healthz"
        }
      }
      dynamic "readiness_probe" {
        for_each = var.ingest_enable_probes ? [1] : []
        content {
          transport = "HTTP"
          port      = 8080
          path      = "/readyz"
        }
      }
    }

    http_scale_rule {
      name                = "http-concurrency"
      concurrent_requests = 50
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]

  lifecycle {
    # Let `az containerapp update --image` roll new revisions without TF
    # reverting them; bump var.ingest_image when you want TF to own the tag.
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}
