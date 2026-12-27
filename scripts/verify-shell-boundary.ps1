[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$selfPath = $PSCommandPath

function Get-RepoFiles {
  param(
    [Parameter(Mandatory)] [string]$Root,
    [Parameter(Mandatory)] [string[]]$IncludePatterns
  )

  Get-ChildItem -Path $Root -Recurse -File -Include $IncludePatterns |
    Where-Object {
      $_.FullName -notlike '*\bin\*' -and
      $_.FullName -notlike '*\obj\*' -and
      $_.FullName -notlike '*\.build\*' -and
      $_.FullName -ne $selfPath
    }
}

$sourceFiles = @(Get-RepoFiles -Root (Join-Path $repoRoot 'src') -IncludePatterns @('*.cs', '*.swift', '*.py', '*.js'))
$sourceFiles += @(Get-RepoFiles -Root (Join-Path $repoRoot 'scripts') -IncludePatterns @('*.ps1'))
$routeMatches = @(Select-String -Path $sourceFiles.FullName -Pattern '"/v1/[^"]+' | ForEach-Object {
  '{0}:{1}:{2}' -f $_.Path, $_.LineNumber, $_.Line.Trim()
})
$disallowedRoutes = @()
foreach ($match in $routeMatches) {
  if ($match -match '"/v1/(interop/|auth/bootstrap/)') {
    continue
  }

  $disallowedRoutes += $match
}

$projectFiles = Get-RepoFiles -Root (Join-Path $repoRoot 'src') -IncludePatterns @('*.csproj', 'Package.swift', '*.slnx')
$engineReferenceMatches = @(Select-String -Path $projectFiles.FullName -Pattern 'ProjectReference|PackageReference.+(Linnaeus\.Engine|Provinode\.Engine)' | ForEach-Object {
  '{0}:{1}:{2}' -f $_.Path, $_.LineNumber, $_.Line.Trim()
})

if ($disallowedRoutes.Count -gt 0 -or $engineReferenceMatches.Count -gt 0) {
  if ($disallowedRoutes.Count -gt 0) {
    Write-Error ("Found non-canonical tester route usage:`n" + ($disallowedRoutes -join "`n"))
  }

  if ($engineReferenceMatches.Count -gt 0) {
    Write-Error ("Found direct engine implementation references in tester projects:`n" + ($engineReferenceMatches -join "`n"))
  }

  exit 1
}

# New Drive calls come only from the committed Engine projection, never a
# second handwritten route list in the presentation/client implementation.
$driveFiles = @(Get-ChildItem (Join-Path $repoRoot 'src/drive-diagnostics') -Recurse -File -Include '*.py','*.js')
$manualDriveRoutes = @(Select-String -Path $driveFiles.FullName -Pattern '/engine/v1/')
if ($manualDriveRoutes.Count -gt 0) { throw 'Drive client contains handwritten Engine routes.' }
$bindings = Get-Content (Join-Path $repoRoot 'src/drive-diagnostics/contracts.json') -Raw | ConvertFrom-Json
if ($bindings.sourceCommit -notmatch '^[a-f0-9]{40}$' -or @($bindings.operations.PSObject.Properties).Count -lt 7) {
    throw 'Drive route projection provenance is invalid.'
}
foreach ($entry in $bindings.operations.PSObject.Properties) {
    # Only the stable, read-only identity projection can bind a medical read.
    # Check the reserved name and ID before the general cloud-path allowance.
    $op = $entry.Value
    if ($entry.Name -eq 'whoAmI' -or $op.operationId -eq 'auth.whoami') {
        if ($entry.Name -cne 'whoAmI' -or $op.operationId -isnot [string] -or $op.operationId -cne 'auth.whoami' -or
            $op.visibility -isnot [string] -or $op.visibility -cne 'stable' -or
            $op.method -isnot [string] -or $op.method -cne 'GET' -or
            $op.path -isnot [string] -or $op.path -cne '/v1/auth/whoami') {
            throw 'Drive projection has an invalid identity read.'
        }
        continue
    }
    $capabilityRoute = $entry.Value.path -match '^/engine/v1/(cloud/|media/artifacts/)'
    # The diagnostic consumer uses only the Engine-owned external-media launch
    # surface and canonical graph observation/control for its bound invocation.
    $graphRoute = switch ($entry.Name) {
        graphPrepareBrowse { $entry.Value.path -ceq '/engine/v1/external-media/tenants/{tenantId}/prepare/browse' }
        graphPrepareAcquire { $entry.Value.path -ceq '/engine/v1/external-media/tenants/{tenantId}/prepare/acquire-retained' }
        graphSubmitBrowse { $entry.Value.path -ceq '/engine/v1/external-media/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/browse' }
        graphSubmitAcquire { $entry.Value.path -ceq '/engine/v1/external-media/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/acquire-retained' }
        graphStatus { $entry.Value.path -ceq '/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/status' }
        graphWatch { $entry.Value.path -ceq '/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/watch' }
        graphCancel { $entry.Value.path -ceq '/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/cancel' }
        default { $false }
    }
    if ((-not $capabilityRoute -and -not $graphRoute) -or $entry.Value.method -notin @('GET', 'POST')) {
        throw 'Drive projection escapes its Engine cloud capability.'
    }
}
Write-Host 'Engine interop tester shell boundary verification passed.'
