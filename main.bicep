// Manheim Heat Index — Azure Infrastructure
// Provisions: Storage Account, Cosmos DB, Function App (Consumption), App Insights

@description('Environment prefix (dev/staging/prod)')
param environment string = 'dev'

@description('Azure region')
param location string = resourceGroup().location

@description('Marketcheck API key — stored in Function App settings, not in Bicep params output')
@secure()
param marketCheckApiKey string

var prefix = 'manheimheat${environment}'
var tags = { project: 'manheim-heat-index', environment: environment }

// ─────────────────────────────────────────────────────────
//  Storage Account (Blob trigger + response archive)
// ─────────────────────────────────────────────────────────

resource storageAccount 'Microsoft.Storage/storageAccounts@2023-01-01' = {
  name: '${prefix}stor'
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-01-01' = {
  parent: storageAccount
  name: 'default'
}

resource runlistsContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blobService
  name: 'manheim-runlists'
  properties: { publicAccess: 'None' }
}

resource responsesContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blobService
  name: 'marketcheck-responses'
  properties: { publicAccess: 'None' }
}

// ─────────────────────────────────────────────────────────
//  Cosmos DB (score cache)
// ─────────────────────────────────────────────────────────

resource cosmosAccount 'Microsoft.DocumentDB/databaseAccounts@2023-11-15' = {
  name: '${prefix}-cosmos'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    locations: [{ locationName: location, failoverPriority: 0 }]
    enableAutomaticFailover: false
    enableFreeTier: true     // free tier covers dev usage; remove for prod
  }
}

resource cosmosDb 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2023-11-15' = {
  parent: cosmosAccount
  name: 'manheim_heat'
  properties: {
    resource: { id: 'manheim_heat' }
    options: { throughput: 400 }
  }
}

resource scoresContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2023-11-15' = {
  parent: cosmosDb
  name: 'vehicle_scores'
  properties: {
    resource: {
      id: 'vehicle_scores'
      partitionKey: { paths: ['/auction_date'], kind: 'Hash' }
      defaultTtl: 604800   // 7 days — scores expire automatically
      indexingPolicy: {
        indexingMode: 'consistent'
        includedPaths: [{ path: '/*' }]
        excludedPaths: [{ path: '/score_data/*' }]   // don't index nested blob
      }
    }
  }
}

// ─────────────────────────────────────────────────────────
//  Application Insights
// ─────────────────────────────────────────────────────────

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: '${prefix}-logs'
  location: location
  tags: tags
  properties: { sku: { name: 'PerGB2018' }, retentionInDays: 30 }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${prefix}-insights'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
  }
}

// ─────────────────────────────────────────────────────────
//  Function App (Consumption plan — Python 3.12)
// ─────────────────────────────────────────────────────────

resource hostingPlan 'Microsoft.Web/serverfarms@2023-01-01' = {
  name: '${prefix}-plan'
  location: location
  tags: tags
  sku: { name: 'Y1', tier: 'Dynamic' }
  kind: 'functionapp'
  properties: { reserved: true }   // required for Linux
}

resource functionApp 'Microsoft.Web/sites@2023-01-01' = {
  name: '${prefix}-func'
  location: location
  tags: tags
  kind: 'functionapp,linux'
  properties: {
    serverFarmId: hostingPlan.id
    siteConfig: {
      linuxFxVersion: 'Python|3.12'
      appSettings: [
        { name: 'AzureWebJobsStorage', value: 'DefaultEndpointsProtocol=https;AccountName=${storageAccount.name};AccountKey=${storageAccount.listKeys().keys[0].value}' }
        { name: 'WEBSITE_CONTENTAZUREFILECONNECTIONSTRING', value: 'DefaultEndpointsProtocol=https;AccountName=${storageAccount.name};AccountKey=${storageAccount.listKeys().keys[0].value}' }
        { name: 'WEBSITE_CONTENTSHARE', value: toLower('${prefix}-func') }
        { name: 'FUNCTIONS_EXTENSION_VERSION', value: '~4' }
        { name: 'FUNCTIONS_WORKER_RUNTIME', value: 'python' }
        { name: 'APPINSIGHTS_INSTRUMENTATIONKEY', value: appInsights.properties.InstrumentationKey }
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
        // Cosmos
        { name: 'COSMOS_ENDPOINT', value: cosmosAccount.properties.documentEndpoint }
        { name: 'COSMOS_KEY', value: cosmosAccount.listKeys().primaryMasterKey }
        { name: 'COSMOS_DATABASE', value: 'manheim_heat' }
        { name: 'COSMOS_CONTAINER_SCORES', value: 'vehicle_scores' }
        // Storage containers
        { name: 'AZURE_STORAGE_CONNECTION_STRING', value: 'DefaultEndpointsProtocol=https;AccountName=${storageAccount.name};AccountKey=${storageAccount.listKeys().keys[0].value}' }
        { name: 'BLOB_CONTAINER_RUNLISTS', value: 'manheim-runlists' }
        { name: 'BLOB_CONTAINER_RAW_RESPONSES', value: 'marketcheck-responses' }
        // Marketcheck
        { name: 'MARKETCHECK_API_KEY', value: marketCheckApiKey }
        { name: 'MARKETCHECK_BASE_URL', value: 'https://mc-api.marketcheck.com/v2' }
        // Geography
        { name: 'NASHVILLE_ZIP', value: '37201' }
        { name: 'NASHVILLE_RADIUS_MILES', value: '100' }
        // Scoring
        { name: 'SUPPLY_HOT_THRESHOLD_DAYS', value: '25' }
        { name: 'SUPPLY_COLD_THRESHOLD_DAYS', value: '60' }
        { name: 'LOT_AGE_HOT_DAYS', value: '14' }
        { name: 'LOT_AGE_COLD_DAYS', value: '45' }
        { name: 'SCORE_CACHE_TTL_HOURS', value: '12' }
        { name: 'ENVIRONMENT', value: environment }
      ]
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
    }
    httpsOnly: true
  }
}

// ─────────────────────────────────────────────────────────
//  Outputs
// ─────────────────────────────────────────────────────────

output functionAppName string = functionApp.name
output functionAppUrl string = 'https://${functionApp.properties.defaultHostName}'
output storageAccountName string = storageAccount.name
output cosmosEndpoint string = cosmosAccount.properties.documentEndpoint
output scoresApiUrl string = 'https://${functionApp.properties.defaultHostName}/api/scores'
output rescoreApiUrl string = 'https://${functionApp.properties.defaultHostName}/api/rescore'
