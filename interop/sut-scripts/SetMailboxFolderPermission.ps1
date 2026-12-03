# SetMailboxFolderPermission.ps1 - pyexchangeserver replacement for the stock
# MS-ASCMD SUT-control script (which remotes into Exchange and runs
# Set-MailboxFolderPermission "<user>:\Calendar" -User Default -AccessRights
# $permission).
#
# Here the write goes through `pyexchange-admin set-folder-permission`, which
# upserts the Calendar folder's "Default" grantee entry in the SQLite store
# the live server has open. Concurrent access is safe by the store's design:
# WAL journal mode + busy_timeout + BEGIN IMMEDIATE serialize writers across
# processes. The CLI validates $permission against the Exchange role names
# ("None", "AvailabilityOnly", "Reviewer", ...) and exits non-zero on an
# unknown role, which this script turns into an adapter failure.
#
# PTF 1.0.7500.0 PowerShell-adapter contract (PowerShellAdapterProxy.cs):
#   * C# parameters arrive as same-named runspace variables:
#     $serverComputerName, $userName, $userPassword, $userDomain, $permission.
#   * The method is void: PTF captures no return value, and this script
#     deliberately leaves nothing in the pipeline.
#   * A terminating exception fails the adapter call (and the test case).
#   * PTF properties surface as $PTFProp_<Name>; note the stock scripts'
#     "$ptfprop<Name>" spelling resolves to $null under this PTF build.
#
# $serverComputerName and $userPassword are deliberately unused: SUT control
# reaches the store through the admin CLI on the same machine, not through a
# remoted, authenticated session.

$script:ErrorActionPreference = "Stop"

# Repo checkout holding the uv-managed venv. Overridable via a ptfconfig
# <Property name="PyExchangeRepoRoot" .../>; defaults to the GitHub Actions
# checkout ($env:GITHUB_WORKSPACE, set for every step of a workflow job).
$repoRoot = $PTFProp_PyExchangeRepoRoot
if ([string]::IsNullOrEmpty($repoRoot)) { $repoRoot = $env:GITHUB_WORKSPACE }
if ([string]::IsNullOrEmpty($repoRoot)) {
    throw "cannot locate the pyexchangeserver checkout: set ptfconfig property PyExchangeRepoRoot or GITHUB_WORKSPACE"
}

# The server's data directory (interop/boot_server.py --work-dir). Overridable
# via ptfconfig property PyExchangeDataDir, then the workflow-level SUT_DIR
# env var; the hardcoded fallback matches SUT_DIR in interop-msascmd.yml.
$dataDir = $PTFProp_PyExchangeDataDir
if ([string]::IsNullOrEmpty($dataDir)) { $dataDir = $env:SUT_DIR }
if ([string]::IsNullOrEmpty($dataDir)) { $dataDir = "C:\interop-sut" }

# Our ptfconfig sets Domain="" and the User*Name properties are full primary
# SMTP addresses, so $userName already names the mailbox; with a non-empty
# domain, compose name@domain the way the stock Get/Set scripts do.
$mailbox = if ([string]::IsNullOrEmpty($userDomain)) { $userName } else { "$userName@$userDomain" }

# Point the admin CLI at the live server's store (SQLAlchemy URL, forward slashes).
$dbPath = (Join-Path $dataDir "interop.db") -replace "\\", "/"
# NOTE: $env: writes outlive this per-call runspace (shared testhost process); safe while every SUT script sets this same value.
$env:PYEXCHANGE_DATABASE_URL = "sqlite+pysqlite:///$dbPath"

# Windows PowerShell 5.1 turns a native command's redirected stderr into
# ErrorRecords, which ErrorActionPreference=Stop makes terminating - so the
# preference is relaxed just around the call, stderr is parked in a temp file
# for diagnostics, and failure is judged on the exit code alone.
$stderrFile = Join-Path ([System.IO.Path]::GetTempPath()) ("pyexadmin-" + [Guid]::NewGuid().ToString("N") + ".err")
$ErrorActionPreference = "Continue"
$stdout = & uv run --quiet --frozen --directory $repoRoot pyexchange-admin set-folder-permission $mailbox $permission --folder calendar --grantee Default 2>$stderrFile
$exitCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
$stderr = if (Test-Path $stderrFile) { [string](Get-Content $stderrFile -Raw) } else { "" }
Remove-Item $stderrFile -Force -ErrorAction SilentlyContinue

if ($exitCode -ne 0) {
    throw "pyexchange-admin set-folder-permission $mailbox $permission failed (exit ${exitCode}): $stdout $stderr"
}
