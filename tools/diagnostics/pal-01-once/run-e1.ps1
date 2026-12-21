# PAL-01 E1 Windows Source preflight (Owner decision 2026-12-21, D7-D10).
# One job, five fresh process generations: OFF, TIMING, OFF, TIMING, ATTRIBUTION.
# Per stack: 4 low-volume single-PPU 8-Site API rounds, then 3 Browser 8x8 rounds
# (same Playwright spec and 5 s post-round wait as Source run 50600232106).
# First natural failure stops the whole job; no retry, no injected delay.
$ErrorActionPreference = 'Stop'
$kit = "$env:RUNNER_TEMP/pal-kit"
$py = "$env:RUNNER_TEMP/.pal-rca-venv/Scripts/python.exe"
$ev = "$env:RUNNER_TEMP/pal-evidence"
$src = (Get-Location).Path
$node = (Get-Command node).Source
$pwshExe = (Get-Command pwsh).Source
$env:PLASMA_FLEET_UI_ENABLED='1'
$env:PLASMA_CONTROL_STATION_MODE='managed'
$env:PLASMA_MANAGER_API_URL='http://127.0.0.1:18180'
$env:PLASMA_MANAGER_PPU_ALIAS='mock-ppu-01'
$env:MOCK_CD_WEB_URL='http://127.0.0.1:15173'
$env:MOCK_CD_CONSOLE_PPU_ALIAS='mock-ppu-01'
$env:PLASMA_INSTALLED_MOCK_FLEET='8x8'
$env:PLASMA_M0_TIMING='1'
$env:PYTHONUNBUFFERED='1'
$Stacks = @('off','timing','off','timing','attribution')
$LowRounds = 4
$BrowserRounds = 3

function Set-Mode([string]$Mode, [string]$TraceDir) {
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  if ($Mode -ne 'off') { $env:PAL_TRACE_DIR = $TraceDir }
  if ($Mode -eq 'timing') { $env:PAL_E0_ABLATE = 'loop,digest,caller' }
}
function Invoke-Helper([string[]]$HelperArgs) {
  # Helpers are never traced: they are the harness, not the system under test.
  $saved = @($env:PAL_TRACE_DIR, $env:PAL_E0_ABLATE)
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  try { $out = & $py -I "$kit/win_e1.py" @HelperArgs; return @{code=$LASTEXITCODE; out=$out} }
  finally {
    if ($saved[0]) { $env:PAL_TRACE_DIR = $saved[0] }
    if ($saved[1]) { $env:PAL_E0_ABLATE = $saved[1] }
  }
}
function Stamp { return ((Invoke-Helper @('stamp')).out | ConvertFrom-Json) }
function Tcp-Snapshot([string]$Path, [string]$Label) {
  $s = Stamp
  Add-Content -Encoding utf8 -LiteralPath $Path -Value "### $Label perf_ns=$($s.perf_ns) wall_ns=$($s.wall_ns)"
  (netstat -s -p tcp) | Add-Content -Encoding utf8 -LiteralPath $Path
}
function Kill-Tree($Process) {
  if ($Process -and -not $Process.HasExited) { & taskkill /PID $Process.Id /T /F 2>&1 | Out-Null }
}
function Wait-PortsFree([int]$Seconds = 60) {
  $ports = @(18180, 15173, 18080, 18081, 18082)
  $clock = [Diagnostics.Stopwatch]::StartNew()
  while ($clock.Elapsed.TotalSeconds -lt $Seconds) {
    $busy = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -in $ports })
    if ($busy.Count -eq 0) { return }
    Start-Sleep -Milliseconds 500
  }
  throw "Listeners still bound after stack teardown: $(@($busy | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)/$($_.OwningProcess)" }) -join ', ')"
}
function Arg([string]$x) { return '"' + $x + '"' }

New-Item -ItemType Directory -Force -Path $ev | Out-Null
# Locked trace activation check under -I (same as Source run).
$env:PAL_TRACE_DIR = "$env:RUNNER_TEMP/pal-trace-probe"
& $py -I -c "import sys; assert 'pal_trace' in sys.modules"
if ($LASTEXITCODE) { throw 'trace startup under -I failed' }
Remove-Item Env:PAL_TRACE_DIR

$firstFailure = $null
$n = 0
foreach ($mode in $Stacks) {
  $n++
  $sd = "$ev/stack-$('{0:00}' -f $n)-$mode"
  New-Item -ItemType Directory -Path $sd, "$sd/trace" | Out-Null
  $traceDir = "$env:RUNNER_TEMP/pal-trace-$n"
  Set-Mode $mode $traceDir
  $manager = $null; $web = $null; $sampler = $null
  $rounds = @()
  $meta = [ordered]@{mode=$mode; stack=$n; trace_mode_env=@{PAL_TRACE_DIR=[bool]$env:PAL_TRACE_DIR; PAL_E0_ABLATE=$env:PAL_E0_ABLATE}}
  try {
    Wait-PortsFree
    Write-Host "E1 stack $n mode=$mode begin UTC $([DateTime]::UtcNow.ToString('o'))"
    $manager = Start-Process -PassThru -FilePath $py -ArgumentList @('-B',(Arg "$kit/windows_manager.py"),'--repo',(Arg $src),'--work',(Arg "$env:RUNNER_TEMP/pal-state-$n"),'--catalog',(Arg "$env:RUNNER_TEMP/pal-product.sqlite3")) -RedirectStandardOutput "$env:RUNNER_TEMP/manager-$n.out" -RedirectStandardError "$env:RUNNER_TEMP/manager-$n.err"
    $clock = [Diagnostics.Stopwatch]::StartNew()
    function Wait-Http([string]$Uri,[scriptblock]$Predicate,[int]$Seconds=180) {
      $c = [Diagnostics.Stopwatch]::StartNew()
      while ($c.Elapsed.TotalSeconds -lt $Seconds) {
        if ($manager -and $manager.HasExited) { throw "Source Manager exited: $($manager.ExitCode)" }
        if ($web -and $web.HasExited) { throw "Source Console exited: $($web.ExitCode)" }
        try { $v = Invoke-RestMethod -Uri $Uri -TimeoutSec 2; if (& $Predicate $v) { return $v } } catch {}
        Start-Sleep -Milliseconds 750
      }
      throw "Source setup did not become ready: $Uri"
    }
    $null = Wait-Http 'http://127.0.0.1:18180/api/health/live' { param($x) $x.ok -eq $true }
    for ($i = 1; $i -le 8; $i++) {
      $alias = 'mock-ppu-{0:00}' -f $i
      $null = Wait-Http "http://127.0.0.1:18180/api/registry/$alias/bootstrap" { param($x) $x.pairing.paired -and $x.pairing.device_authenticated -and $x.pairing.ppu_class -eq 'mock' }
    }
    $web = Start-Process -PassThru -FilePath $node -WorkingDirectory "$src/controller/web" -ArgumentList @('node_modules/vite/bin/vite.js','--host','127.0.0.1','--port','15173','--strictPort') -RedirectStandardOutput "$sd/console.out" -RedirectStandardError "$sd/console.err"
    $null = Wait-Http 'http://127.0.0.1:15173/api/fleet' { param($x) $null -ne $x }
    $meta.setup_seconds = $clock.Elapsed.TotalSeconds
    $all = Get-CimInstance Win32_Process
    $roleProcs = @($all | Where-Object { $_.CommandLine -match 'plasma_server\.mock_fleet_role.+--fleet-size 8' -and $_.CommandLine -like "*pal-state-$n*" })
    $roleProcs = @($roleProcs | Where-Object { $_.ProcessId -notin @($roleProcs.ParentProcessId) })
    if ($roleProcs.Count -ne 3) { throw "Expected three shared role workers, observed $($roleProcs.Count)" }
    $managerLeaf = @($all | Where-Object { $_.ParentProcessId -eq $manager.Id -and $_.CommandLine -like "*windows_manager.py*" })
    $managerPid = if ($managerLeaf.Count -eq 1) { [int]$managerLeaf[0].ProcessId } else { [int]$manager.Id }
    $pids = [ordered]@{manager=$managerPid; launcher=$manager.Id; console=$web.Id}
    foreach ($r in $roleProcs) { if ($r.CommandLine -match '--role (\w+)') { $pids[$Matches[1]] = [int]$r.ProcessId } }
    $meta.pids = $pids
    $sampleCmd = "& '$kit/collect-windows.ps1' -ProcessId @($((@($managerPid,$web.Id)+@($roleProcs.ProcessId)) -join ',')) -Output '$sd/windows-perf.jsonl' -Seconds 1800"
    $sampler = Start-Process -PassThru -FilePath $pwshExe -ArgumentList @('-NoProfile','-EncodedCommand',[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($sampleCmd)))

    # Low-volume segment (observer-effect thresholds, T02 7.1).
    Tcp-Snapshot "$sd/netstat-tcp.txt" 'before-low'
    $low = Invoke-Helper @('low','--out',"$sd/low-rounds.json",'--rounds',"$LowRounds")
    Tcp-Snapshot "$sd/netstat-tcp.txt" 'after-low'
    if ($low.code -eq 2) { $meta.low_volume = 'BLOCKED: helper tool error (see low-rounds.json)' }
    elseif (Test-Path "$sd/low-rounds.json") { $rounds += @(Get-Content -Raw "$sd/low-rounds.json" | ConvertFrom-Json) }
    if ($low.code -eq 1) { throw "Natural failure in low-volume round (stack $n $mode); no rerun" }

    # Browser 8x8 rounds (Source workload).
    Push-Location "$src/controller/web/e2e"
    try {
      for ($i = 1; $i -le $BrowserRounds; $i++) {
        if ($manager.HasExited -or $web.HasExited -or -not (Get-Process -Id $managerPid -ErrorAction SilentlyContinue)) { throw "Source process did not survive round $i" }
        $b = Stamp
        Write-Host "E1 stack $n $mode browser round $i begin UTC $([DateTime]::UtcNow.ToString('o')); Manager PID=$managerPid"
        $ErrorActionPreference = 'Continue'
        & $node node_modules/@playwright/test/cli.js test --config=playwright.mock-cd.config.ts installed-mock-batch.spec.ts --reporter=line 2>&1 |
          Tee-Object -FilePath "$sd/round-$i.log"
        $testExit = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        $e = Stamp
        $rec = [ordered]@{round=$LowRounds + $i; kind='full'; mono_begin_ns=[long]$b.perf_ns; mono_end_ns=[long]$e.perf_ns;
          monotonic_begin_ns=[long]$b.monotonic_ns; monotonic_end_ns=[long]$e.monotonic_ns; wall_begin_ns=[long]$b.wall_ns; wall_end_ns=[long]$e.wall_ns;
          elapsed_s=($e.perf_ns - $b.perf_ns) / 1e9; failure=$null}
        $p = @(Select-String -LiteralPath "$sd/round-$i.log" -Pattern 'Installed Control Station Mock Batch:')
        if ($testExit -ne 0 -or $p.Count -ne 1) { $rec.failure = "Playwright exit $testExit, proofs $($p.Count)" }
        else {
          $proof = ($p[0].Line -replace '^.*Installed Control Station Mock Batch: ','') | ConvertFrom-Json
          $rec.outcome = $proof.outcome; $rec.units = $proof.jobs.Count; $rec.batch_id = $proof.batch_id
          $rec.units_pass = if ($proof.outcome -eq 'PASS') { $proof.jobs.Count } else { $null }
          $rec.safe_off_true = @($proof.jobs | Where-Object { $_.safe_off -eq $true }).Count
          if ($proof.outcome -ne 'PASS' -or $proof.jobs.Count -ne 64 -or $rec.safe_off_true -ne 64) { $rec.failure = 'Batch incomplete or not SAFE_OFF' }
        }
        $rounds += [pscustomobject]$rec
        Tcp-Snapshot "$sd/netstat-tcp.txt" "after-browser-$i"
        if ($rec.failure) { throw "Natural failure in browser round $i (stack $n $mode): $($rec.failure); no rerun" }
        Start-Sleep -Seconds 5
      }
    } finally { Pop-Location }
  } catch {
    $firstFailure = "stack $n ($mode): $($_.Exception.Message)"
    $meta.failure = $firstFailure
    Write-Warning $firstFailure
  } finally {
    # Flush probe before stopping (kill skips atexit), then stop the whole tree, then copy.
    if ($mode -ne 'off') { $null = Invoke-Helper @('probe') }
    $meta.probe_end = (Stamp)
    foreach ($p in @($sampler, $web, $manager)) { Kill-Tree $p }
    # Manager logs stay in RUNNER_TEMP: export only M0 timing lines, plus a tail on failure.
    foreach ($f in @("manager-$n.err","manager-$n.out")) {
      $lp = "$env:RUNNER_TEMP/$f"
      if (Test-Path -LiteralPath $lp) {
        Select-String -LiteralPath $lp -Pattern 'PLASMA_M0 ' | ForEach-Object { $_.Line } | Add-Content -Encoding utf8 "$sd/m0.log"
        if ($meta.failure) { Get-Content -LiteralPath $lp -Tail 300 | Set-Content -Encoding utf8 "$sd/$f.tail" }
      }
    }
    if (Test-Path -LiteralPath $traceDir) { Get-ChildItem -LiteralPath $traceDir -Filter 'trace-*.jsonl' | Copy-Item -Destination "$sd/trace" }
    ConvertTo-Json -InputObject @($rounds) -Depth 6 | Set-Content -Encoding utf8 "$sd/rounds.json"
    $meta | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 "$sd/meta.json"
  }
  if ($firstFailure) { break }
}
@{first_failure=$firstFailure; stacks_planned=$Stacks; stacks_run=$n} | ConvertTo-Json | Set-Content -Encoding utf8 "$ev/e1-summary.json"
if ($firstFailure) { Write-Warning "E1 stopped at first natural failure: $firstFailure" }
