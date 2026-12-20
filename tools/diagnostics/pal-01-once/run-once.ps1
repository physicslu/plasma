$ErrorActionPreference = 'Stop'
$kit = "$env:RUNNER_TEMP/pal-kit"
$py = "$env:RUNNER_TEMP/.pal-rca-venv/Scripts/python.exe"
$ev = "$env:RUNNER_TEMP/pal-evidence"
$trace = "$env:RUNNER_TEMP/pal-trace"
$src = (Get-Location).Path
$env:PLASMA_FLEET_UI_ENABLED='1'
$env:PLASMA_CONTROL_STATION_MODE='managed'
$env:PLASMA_MANAGER_API_URL='http://127.0.0.1:18180'
$env:PLASMA_MANAGER_PPU_ALIAS='mock-ppu-01'
$env:MOCK_CD_WEB_URL='http://127.0.0.1:15173'
$env:MOCK_CD_CONSOLE_PPU_ALIAS='mock-ppu-01'
$env:PLASMA_INSTALLED_MOCK_FLEET='8x8'
$env:PAL_TRACE_DIR="$env:RUNNER_TEMP/pal-trace-probe"
& $py -I -c "import sys; assert 'pal_trace' in sys.modules"
if ($LASTEXITCODE) { throw 'trace startup under -I failed' }
$env:PAL_TRACE_DIR=$trace
$env:PYTHONUNBUFFERED='1'
$manager = $null; $web=$null; $sampler=$null
function Wait-Http([string]$Uri,[scriptblock]$Predicate,[int]$Seconds=120) {
  $clock=[Diagnostics.Stopwatch]::StartNew()
  while ($clock.Elapsed.TotalSeconds -lt $Seconds) {
    if ($manager -and $manager.HasExited) { throw "Source Manager exited: $($manager.ExitCode)" }
    if ($web -and $web.HasExited) { throw "Source Console exited: $($web.ExitCode)" }
    try { $v=Invoke-RestMethod -Uri $Uri -TimeoutSec 2; if (& $Predicate $v) { return $v } } catch {}
    Start-Sleep -Milliseconds 750
  }
  throw "Source setup did not become ready: $Uri"
}
function Arg([string]$x) { return '"' + $x + '"' }
try {
  $manager=Start-Process -PassThru -FilePath $py -ArgumentList @('-B',(Arg "$kit/windows_manager.py"),'--repo',(Arg $src),'--work',(Arg "$env:RUNNER_TEMP/pal-state"),'--catalog',(Arg "$env:RUNNER_TEMP/pal-product.sqlite3")) -RedirectStandardOutput "$env:RUNNER_TEMP/pal-manager.out" -RedirectStandardError "$env:RUNNER_TEMP/pal-manager.err"
  $null=Wait-Http 'http://127.0.0.1:18180/api/health/live' { param($x) $x.ok -eq $true }
  for ($i=1;$i -le 8;$i++) {
    $alias='mock-ppu-{0:00}' -f $i
    $null=Wait-Http "http://127.0.0.1:18180/api/registry/$alias/bootstrap" { param($x) $x.pairing.paired -and $x.pairing.device_authenticated -and $x.pairing.ppu_class -eq 'mock' }
  }
  $node=(Get-Command node).Source
  $web=Start-Process -PassThru -FilePath $node -WorkingDirectory "$src/controller/web" -ArgumentList @('node_modules/vite/bin/vite.js','--host','127.0.0.1','--port','15173','--strictPort') -RedirectStandardOutput "$env:RUNNER_TEMP/pal-console.out" -RedirectStandardError "$env:RUNNER_TEMP/pal-console.err"
  $null=Wait-Http 'http://127.0.0.1:15173/api/fleet' { param($x) $null -ne $x }
  $all=Get-CimInstance Win32_Process
  $roles=@($all | Where-Object { $_.CommandLine -match 'plasma_server\.mock_fleet_role.+--fleet-size 8' -and $_.CommandLine -like "*pal-state*" })
  # Windows venv can have a stub and a real Python process with the same command line; count leaf workers.
  $roles=@($roles | Where-Object { $_.ProcessId -notin @($roles.ParentProcessId) })
  if ($roles.Count -ne 3) { throw "Expected three shared role workers, observed $($roles.Count)" }
  $managerLeaf=@($all | Where-Object { $_.ParentProcessId -eq $manager.Id -and $_.CommandLine -like "*windows_manager.py*" })
  $managerPid=if ($managerLeaf.Count -eq 1) { [int]$managerLeaf[0].ProcessId } else { [int]$manager.Id }
  @{manager_pid=$managerPid; launcher_pid=$manager.Id; role_pids=@($roles.ProcessId); logical_ppus=8; sites_per_ppu=8} | ConvertTo-Json | Set-Content -Encoding utf8 "$ev/topology.json"
  $sampleCmd="& '$kit/collect-windows.ps1' -ProcessId @($((@($managerPid,$web.Id)+@($roles.ProcessId)) -join ',')) -Output '$ev/windows-perf.jsonl' -Seconds 2700"
  $encoded=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($sampleCmd))
  $sampler=Start-Process -PassThru -FilePath (Get-Command pwsh).Source -ArgumentList @('-NoProfile','-EncodedCommand',$encoded)
  Push-Location "$src/controller/web/e2e"
  try {
    for ($i=1;$i -le 6;$i++) {
      if ($manager.HasExited -or $web.HasExited -or -not (Get-Process -Id $managerPid -ErrorAction SilentlyContinue)) { throw "Source process did not survive round $i" }
      Write-Host "Source round $i begin UTC $([DateTime]::UtcNow.ToString('o')); Manager PID=$managerPid"
      $ErrorActionPreference='Continue'
      & $node node_modules/@playwright/test/cli.js test --config=playwright.mock-cd.config.ts installed-mock-batch.spec.ts --reporter=line 2>&1 |
        Tee-Object -FilePath "$ev/round-$i.log"
      $testExit=$LASTEXITCODE
      $ErrorActionPreference='Stop'
      if ($testExit -ne 0) { throw "Source round $i did not pass; preserve first natural failure, no rerun" }
      $p=@(Select-String -LiteralPath "$ev/round-$i.log" -Pattern 'Installed Control Station Mock Batch:')
      if ($p.Count -ne 1) { throw "Source round $i produced no unique Batch proof" }
      $proof=($p[0].Line -replace '^.*Installed Control Station Mock Batch: ','') | ConvertFrom-Json
      if ($proof.outcome -ne 'PASS' -or $proof.jobs.Count -ne 64 -or @($proof.jobs | Where-Object {$_.safe_off -ne $true}).Count -ne 0) { throw "Source round $i incomplete or not SAFE_OFF" }
      Start-Sleep -Seconds 5
      $post=Get-Process -Id $managerPid
      @{round=$i;manager_pid=$managerPid;manager_private_bytes=$post.PrivateMemorySize64;batch_id=$proof.batch_id;sites=64;safe_off=64} |
        ConvertTo-Json -Compress | Add-Content -Encoding utf8 "$ev/rounds.jsonl"
    }
  } finally { Pop-Location }
} finally {
  if ($trace -and (Test-Path -LiteralPath $trace)) {
    # Copy only the timing telemetry, never the local registry, receipts or credentials.
    Get-ChildItem -LiteralPath $trace -Filter 'trace-*.jsonl' | Copy-Item -Destination $ev
  }
  foreach ($process in @($sampler,$web,$manager)) {
    if ($process -and -not $process.HasExited) { Stop-Process -Id $process.Id -ErrorAction SilentlyContinue }
  }
}
