# GetMailboxFolderPermission.ps1 - pyexchangeserver replacement for the stock
# MS-ASCMD SUT-control script (which remotes into Exchange and returns
# (Get-MailboxFolderPermission "<user>:\Calendar" -User Default).AccessRights).
#
# Here the value comes from `pyexchange-admin get-folder-permission`, which
# reads the Calendar folder's "Default" grantee entry from the SQLite store
# the live server has open (WAL + busy_timeout make the concurrent read safe)
# and prints the bare role name - "AvailabilityOnly" on a fresh mailbox,
# "None"/"Reviewer"/... once set. MS-ASCMD S13/TC21 asserts the first read is
# non-empty, sets "None", asserts the re-read equals "None", then restores.
#
# PTF 1.0.7500.0 PowerShell-adapter contract (PowerShellAdapterProxy.cs):
#   * C# parameters arrive as same-named runspace variables:
#     $serverComputerName, $userName, $userPassword, $userDomain.
#   * The LAST object left in the pipeline is taken as the string return
#     value (an empty pipeline throws), so all helper output is captured into
#     variables and only the final role-name string escapes.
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
# for diagnostics, and failure is judged on the exit code alone. Capturing
# stdout separately also guarantees $stdout holds only the CLI's answer.
$stderrFile = Join-Path ([System.IO.Path]::GetTempPath()) ("pyexadmin-" + [Guid]::NewGuid().ToString("N") + ".err")
$ErrorActionPreference = "Continue"
$stdout = & uv run --quiet --frozen --directory $repoRoot pyexchange-admin get-folder-permission $mailbox --folder calendar --grantee Default 2>$stderrFile
$exitCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
$stderr = if (Test-Path $stderrFile) { [string](Get-Content $stderrFile -Raw) } else { "" }
Remove-Item $stderrFile -Force -ErrorAction SilentlyContinue

if ($exitCode -ne 0) {
    throw "pyexchange-admin get-folder-permission $mailbox failed (exit ${exitCode}): $stdout $stderr"
}

# The CLI prints the bare role name on a single stdout line; take the last
# non-empty line defensively and return it as the adapter's string value.
$lines = @($stdout | ForEach-Object { "$_".Trim() } | Where-Object { $_ -ne "" })
if ($lines.Count -eq 0) {
    throw "pyexchange-admin get-folder-permission $mailbox printed nothing; stderr: $stderr"
}
return $lines[-1]
