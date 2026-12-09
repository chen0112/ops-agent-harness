// Ops Agent Harness on Azure: Container Apps (API) + PostgreSQL Flexible Server + Log Analytics.
// The container image must already be in the ACR named by `acrName` (scripts/deploy_azure.sh builds it).

@description('Azure region; defaults to the resource group location.')
param location string = resourceGroup().location

@description('Prefix for resource names.')
param namePrefix string = 'opsagent'

@description('Existing Azure Container Registry holding the image.')
param acrName string

param imageTag string = 'latest'

param pgAdminUser string = 'harnessadmin'

@secure()
param pgAdminPassword string

@secure()
@description('Required: every endpoint except /health needs header X-API-Key with this value.')
param apiKey string

@secure()
@description('Optional. Empty -> the app uses the offline mock LLM.')
param deepseekApiKey string = ''

var suffix = uniqueString(resourceGroup().id)
var dbName = 'agent_harness'

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: acrName
}

resource logs 'Microsoft.OperationalInsights/workspaces@2022-10-01' = {
  name: '${namePrefix}-logs-${suffix}'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2022-12-01' = {
  name: '${namePrefix}-pg-${suffix}'
  location: location
  sku: {
    name: 'Standard_B1ms'
    tier: 'Burstable'
  }
  properties: {
    version: '15'
    administratorLogin: pgAdminUser
    administratorLoginPassword: pgAdminPassword
    storage: { storageSizeGB: 32 }
    backup: {
      backupRetentionDays: 7
      geoRedundantBackup: 'Disabled'
    }
    highAvailability: { mode: 'Disabled' }
  }
}

resource pgDb 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2022-12-01' = {
  parent: pg
  name: dbName
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

// 0.0.0.0 - 0.0.0.0 is Azure's special rule for "allow Azure services" (not the internet).
resource pgAllowAzure 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2022-12-01' = {
  parent: pg
  name: 'AllowAzureServices'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
}

resource env 'Microsoft.App/managedEnvironments@2023-05-01' = {
  name: '${namePrefix}-env-${suffix}'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

var databaseUrl = 'postgresql+psycopg://${pgAdminUser}:${uriComponent(pgAdminPassword)}@${pg.properties.fullyQualifiedDomainName}:5432/${dbName}?sslmode=require'

var baseSecrets = [
  { name: 'acr-password', value: acr.listCredentials().passwords[0].value }
  { name: 'database-url', value: databaseUrl }
  { name: 'api-key', value: apiKey }
]
var deepseekSecret = empty(deepseekApiKey) ? [] : [ { name: 'deepseek-api-key', value: deepseekApiKey } ]

var baseEnv = [
  { name: 'DATABASE_URL', secretRef: 'database-url' }
  { name: 'API_KEY', secretRef: 'api-key' }
  { name: 'LLM_PROVIDER', value: 'auto' }
  { name: 'LOG_LEVEL', value: 'INFO' }
]
var deepseekEnv = empty(deepseekApiKey) ? [] : [ { name: 'DEEPSEEK_API_KEY', secretRef: 'deepseek-api-key' } ]

resource app 'Microsoft.App/containerApps@2023-05-01' = {
  name: '${namePrefix}-api'
  location: location
  dependsOn: [ pgDb, pgAllowAzure ]
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        {
          server: acr.properties.loginServer
          username: acr.listCredentials().username
          passwordSecretRef: 'acr-password'
        }
      ]
      secrets: concat(baseSecrets, deepseekSecret)
    }
    template: {
      containers: [
        {
          name: 'api'
          image: '${acr.properties.loginServer}/ops-agent-harness:${imageTag}'
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(baseEnv, deepseekEnv)
          probes: [
            {
              type: 'Liveness'
              httpGet: { path: '/health', port: 8000 }
              initialDelaySeconds: 10
              periodSeconds: 30
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0 // scale to zero when idle; first request after idle takes a few seconds
        maxReplicas: 1
      }
    }
  }
}

output url string = 'https://${app.properties.configuration.ingress.fqdn}'
output postgresHost string = pg.properties.fullyQualifiedDomainName
