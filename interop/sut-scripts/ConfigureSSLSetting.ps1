# ConfigureSSLSetting.ps1 - pyexchangeserver no-op replacement for the stock
# Common script (which remotes into IIS on the Exchange box and toggles the
# Microsoft-Server-ActiveSync vdir's SSL requirement).
#
# Our server is HTTPS-only on a single port (https://localhost:8443); there is
# no SSL setting to toggle, and no plain-HTTP endpoint to fall back to. The
# only MS-ASHTTP case that calls this adapter method is MSASHTTP_S02_TC03
# (445 Server Error over HTTP), which is excluded from the enabled selection.
# The stub exists so PTF PowerShell-adapter construction and run-dir staging
# never fail: PTF requires a same-named .ps1 for every method declared on
# IMS_ASHTTPSUTControlAdapter, whether or not a selected case invokes it.
#
# PTF 1.0.7500.0 PowerShell-adapter contract (see DeleteDevice.ps1 for the
# full notes): the C# parameters arrive as same-named runspace variables -
# here $serverComputerName, $userName, $userPassword, $userDomain, $enableSSL
# - and the LAST object left in the pipeline is the bool return value. All
# five parameters are deliberately unused.

return $true
