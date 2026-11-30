# What turns an upload into a run.
#
# The system topic is the storage account's stream of events. The
# subscription picks out one kind (a CSV created in the feed container) and
# delivers it to the parser function.
#
# The endpoint is the function's Azure resource ID, not a webhook URL, so
# there is no function key to store: Event Grid is authorised through Azure
# itself.

resource "azurerm_eventgrid_system_topic" "storage" {
  name                = "evgt-${var.name_prefix}-storage"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  source_resource_id  = azurerm_storage_account.main.id
  topic_type          = "Microsoft.Storage.StorageAccounts"
  tags                = local.tags

  # No storage account here has keys, so to write a dead-lettered event the
  # topic needs an identity with a role on the dead-letter account.
  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.eventgrid.id]
  }
}

# What Event Grid writes dead-lettered events as. Its own identity, not the
# pipeline's: it can write to the dead-letter storage account and nothing
# else. The role is on the account, not the container, because Event Grid
# rejects a container-scoped one ("Managed Identity Authorization Error").
resource "azurerm_user_assigned_identity" "eventgrid" {
  name                = "id-${var.name_prefix}-eventgrid"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_role_assignment" "eventgrid_dead_letter" {
  scope                = azurerm_storage_account.dead_letter.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.eventgrid.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_eventgrid_system_topic_event_subscription" "hr_feed" {
  count = var.event_subscription_enabled ? 1 : 0

  name                = "hr-feed-to-parser"
  system_topic        = azurerm_eventgrid_system_topic.storage.name
  resource_group_name = azurerm_resource_group.main.name

  # BlobCreated fires once a blob is fully written, not while it uploads.
  included_event_types = ["Microsoft.Storage.BlobCreated"]

  subject_filter {
    subject_begins_with = "/blobServices/default/containers/${azurerm_storage_container.hr_feed.name}/blobs/"
    subject_ends_with   = ".csv"
  }

  azure_function_endpoint {
    function_id          = "${azapi_resource.function_app.id}/functions/parser"
    max_events_per_batch = 1
    # Azure's default, stated so the plan doesn't report it as a change.
    preferred_batch_size_in_kilobytes = 64
  }

  # If the parser is down or failing, keep trying for an hour, then give up.
  # The export stays in the container either way and can be uploaded again.
  retry_policy {
    max_delivery_attempts = 10
    event_time_to_live    = 60
  }

  # An event given up on is written here instead of being dropped. Each
  # failed delivery also logs a "feed:" line, which raises the alert.
  storage_blob_dead_letter_destination {
    storage_account_id          = azurerm_storage_account.dead_letter.id
    storage_blob_container_name = azurerm_storage_container.dead_letter.name
  }

  dead_letter_identity {
    type                   = "UserAssigned"
    user_assigned_identity = azurerm_user_assigned_identity.eventgrid.id
  }

  depends_on = [azurerm_role_assignment.eventgrid_dead_letter]
}
