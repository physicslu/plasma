# PAL-01 E6-T02/T03 Windows A5 controlled A/B (Owner E6 authorization 2026-12-22).
# One Windows job, one exact Source HEAD, one venv. The ONLY difference between arms is the
# listen backlog of the shared Mock gateway role (A = stdlib 5, B = 64), applied in the
# disposable venv by pal_a5_backlog.pth and verified per stack from the recorded listen() value
# (fail-closed). Same Manager, workload, trace configuration, timeout, retry and threads.
#
# Pre-registered order (fresh process generation per stack; ABBA blocks):
#   block 1 OFF    A B B A   S02 1x8 x6, S05api 8x8 x4, then Gateway burst cells (+ETW once per arm)
#   block 2 TIMING A B B A   S02 x4, S05api x3
#   block 3 OFF    B A A B   S02 x6, S05api x4
#   block 4 TIMING B A A B   S02 x4, S05api x3
# The remaining budget is checked before every stack, round and burst stage; whatever does not
# fit is recorded as skipped, never squeezed in. External diagnostic commands each run under
# their own cap. First natural failure stops the job; no retry, no injected delay, no rerun.
$ErrorActionPreference = 'Stop'
$kit = "$env:RUNNER_TEMP/pal-kit"
$py = "$env:RUNNER_TEMP/.pal-rca-venv/Scripts/python.exe"
$ev = "$env:RUNNER_TEMP/pal-evidence"
$src = (Get-Location).Path
$pwshExe = (Get-Command pwsh).Source
$env:PLASMA_INSTALLED_MOCK_FLEET='8x8'
$env:PLASMA_M0_TIMING='1'
$env:PYTHONUNBUFFERED='1'
$Backlog = @{A='record'; B='64'}
$Expect = @{A=5; B=64}
function St([int]$Block, [string]$Mode, [string]$Arm) {
  $rounds = if ($Mode -eq 'off') { @(@{kind='S02'; ppus=1; rounds=6}, @{kind='S05api'; ppus=8; rounds=4}) }
            else { @(@{kind='S02'; ppus=1; rounds=4}, @{kind='S05api'; ppus=8; rounds=3}) }
  return @{block=$Block; mode=$Mode; arm=$Arm; plan=$rounds; burst=($Block -eq 1)}
}
$Stacks = @(
  (St 1 off A), (St 1 off B), (St 1 off B), (St 1 off A),
  (St 2 timing A), (St 2 timing B), (St 2 timing B), (St 2 timing A),
  (St 3 off B), (St 3 off A), (St 3 off A), (St 3 off B),
  (St 4 timing B), (St 4 timing A), (St 4 timing A), (St 4 timing B))
# Run step cap 56 min (job 65): nothing starts unless its worst case ends inside this budget.
$ScriptBudgetMinutes = 50
$StackSetupMinutes = 2
$RoundReserveMinutes = 1.5
$BurstReserveMinutes = 6.5
$StackTeardownMinutes = 1.5
$jobClock = [Diagnostics.Stopwatch]::StartNew()
function Left { return $ScriptBudgetMinutes - $jobClock.Elapsed.TotalMinutes }

function Set-Mode([string]$Mode, [string]$TraceDir) {
  Remove-Item Env:PAL_TRACE_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:PAL_E0_ABLATE -ErrorAction SilentlyContinue
  if ($Mode -ne 'off') { $env:PAL_TRACE_DIR = $TraceDir; $env:PAL_E0_ABLATE = 'loop,digest,caller' }
}
function Clear-Diag { foreach ($n in 'PAL_TRACE_DIR','PAL_E0_ABLATE','PAL_A5_GATEWAY_BACKLOG','PAL_A5_MARKER_DIR') { Remove-Item "Env:$n" -ErrorAction SilentlyContinue } }
function Invoke-Helper([string]$Script, [string[]]$HelperArgs) {
  # Helpers are the harness, not the system under test: never traced, never switched.
  $saved = @{}; foreach ($n in 'PAL_TRACE_DIR','PAL_E0_ABLATE','PAL_A5_GATEWAY_BACKLOG','PAL_A5_MARKER_DIR') { $saved[$n] = [Environment]::GetEnvironmentVariable($n) }
  Clear-Diag
  try { $out = & $py -I "$kit/$Script" @HelperArgs; return @{code=$LASTEXITCODE; out=$out} }
  finally { foreach ($n in $saved.Keys) { if ($saved[$n]) { [Environment]::SetEnvironmentVariable($n, $saved[$n]) } } }
}
function Stamp { return ((Invoke-Helper 'win_e1.py' @('stamp')).out | ConvertFrom-Json) }
function TcpStats { return ((Invoke-Helper 'win_a5.py' @('tcpstats')).out | ConvertFrom-Json) }
$CapErrors = [Collections.ArrayList]::new()
function Invoke-Capped([string]$Exe, [string[]]$ArgList, [int]$Seconds, [string]$OutFile) {
  $tmp = "$env:RUNNER_TEMP/capped-$([guid]::NewGuid().ToString('N'))"
  $p = Start-Process -PassThru -NoNewWindow -FilePath $Exe -ArgumentList $ArgList -RedirectStandardOutput "$tmp.out" -RedirectStandardError "$tmp.err"
  $null = $p.Handle
  $done = $p.WaitForExit($Seconds * 1000)
  if (-not $done) { & taskkill /PID $p.Id /T /F 2>&1 | Out-Null; Start-Sleep -Milliseconds 300 }
  foreach ($f in @("$tmp.out", "$tmp.err")) { if (Test-Path -LiteralPath $f) { Get-Content -LiteralPath $f | Add-Content -Encoding utf8 -LiteralPath $OutFile; Remove-Item -LiteralPath $f -ErrorAction SilentlyContinue } }
  if (-not $done) {
    $msg = "CAP_EXCEEDED ${Seconds}s: $Exe $($ArgList -join ' ')"
    Add-Content -Encoding utf8 -LiteralPath $OutFile -Value $msg
    $null = $CapErrors.Add(@{utc=[DateTime]::UtcNow.ToString('o'); error=$msg})
    return $null
  }
  return $p.ExitCode
}
function Invoke-HelperCapped([string]$Script, [string[]]$HelperArgs, [int]$Seconds, [string]$OutFile) {
  $saved = @{}; foreach ($n in 'PAL_TRACE_DIR','PAL_E0_ABLATE','PAL_A5_GATEWAY_BACKLOG','PAL_A5_MARKER_DIR') { $saved[$n] = [Environment]::GetEnvironmentVariable($n) }
  Clear-Diag
  try { return Invoke-Capped $py (@('-I', (Arg "$kit/$Script")) + $HelperArgs) $Seconds $OutFile }
  finally { foreach ($n in $saved.Keys) { if ($saved[$n]) { [Environment]::SetEnvironmentVariable($n, $saved[$n]) } } }
}
function Kill-Tree($Process) {
  $ErrorActionPreference = 'Continue'
  if ($Process -and -not $Process.HasExited) { & taskkill /PID $Process.Id /T /F 2>&1 | Out-Null }
}
function Stop-StackProcesses([string]$Marker) {
  $ErrorActionPreference = 'Continue'
  Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*$Marker*" -and $_.ProcessId -ne $PID } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
function Wait-PortsFree([int]$Seconds = 60) {
  $ports = @(18180, 18080, 18081, 18082)
  $clock = [Diagnostics.Stopwatch]::StartNew()
  while ($clock.Elapsed.TotalSeconds -lt $Seconds) {
    $busy = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -in $ports })
    if ($busy.Count -eq 0) { return }
    Start-Sleep -Milliseconds 500
  }
  throw "Listeners still bound after stack teardown: $(@($busy | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)/$($_.OwningProcess)" }) -join ', ')"
}
function Arg([string]$x) { return '"' + $x + '"' }
function Idle([string]$Label, [int]$Seconds, $Meta) {
  $b = Stamp; Start-Sleep -Seconds $Seconds; $e = Stamp
  $Meta.idle_windows += @([ordered]@{label=$Label; perf_begin_ns=[long]$b.perf_ns; perf_end_ns=[long]$e.perf_ns; wall_begin_ns=[long]$b.wall_ns; wall_end_ns=[long]$e.wall_ns})
}

New-Item -ItemType Directory -Force -Path $ev | Out-Null
Clear-Diag
# Locked activation checks under -I: trace module loads only with PAL_TRACE_DIR; the A5 switch
# module loads only with PAL_A5_GATEWAY_BACKLOG and acts only in a gateway-role argv.
$env:PAL_TRACE_DIR = "$env:RUNNER_TEMP/pal-trace-probe"
& $py -I -c "import sys; assert 'pal_trace' in sys.modules"
if ($LASTEXITCODE) { throw 'trace startup under -I failed' }
Clear-Diag
& $py -I -c "import sys; assert 'pal_trace' not in sys.modules and 'pal_a5_backlog' not in sys.modules"
if ($LASTEXITCODE) { throw 'diagnostic modules load without opt-in' }
$env:PAL_A5_GATEWAY_BACKLOG = '64'
& $py -I -c "import sys, http.server; assert 'pal_a5_backlog' in sys.modules and http.server.ThreadingHTTPServer.request_queue_size == 5"
if ($LASTEXITCODE) { throw 'A5 switch acted outside the gateway role' }
Clear-Diag
$null = Invoke-HelperCapped 'win_e1.py' @('clock') 60 "$ev/clock-resolution.json"

$firstFailure = $null
$n = 0
$ran = @()
foreach ($st in $Stacks) {
  $n++
  $tag = "b$($st.block)-$($st.mode)-$($st.arm)"
  $sd = "$ev/stack-$('{0:00}' -f $n)-$tag"
  New-Item -ItemType Directory -Path $sd, "$sd/trace", "$sd/listen" | Out-Null
  $meta = [ordered]@{stack=$n; block=$st.block; mode=$st.mode; arm=$st.arm; expected_listen_backlog=$Expect[$st.arm];
    trace_mode_env=$null; skipped=@(); idle_windows=@()}
  $need = $StackSetupMinutes + $StackTeardownMinutes + $RoundReserveMinutes
  if ((Left) -lt $need) {
    $meta.skipped += @("whole stack: time budget (left $([math]::Round((Left),1)) min)")
    $meta | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 "$sd/meta.json"; continue
  }
  Set-Mode $st.mode "$sd/trace"
  $env:PAL_A5_GATEWAY_BACKLOG = $Backlog[$st.arm]
  $env:PAL_A5_MARKER_DIR = "$sd/listen"
  $meta.trace_mode_env = @{PAL_TRACE_DIR=[bool]$env:PAL_TRACE_DIR; PAL_E0_ABLATE=$env:PAL_E0_ABLATE; PAL_A5_GATEWAY_BACKLOG=$env:PAL_A5_GATEWAY_BACKLOG}
  $manager = $null; $sampler = $null
  $rounds = @()
  try {
    Wait-PortsFree
    Write-Host "A5 stack $n $tag begin UTC $([DateTime]::UtcNow.ToString('o')); left $([math]::Round((Left),1)) min"
    $manager = Start-Process -PassThru -FilePath $py -ArgumentList @('-B',(Arg "$kit/windows_manager.py"),'--repo',(Arg $src),'--work',(Arg "$env:RUNNER_TEMP/pal-state-$n"),'--catalog',(Arg "$env:RUNNER_TEMP/pal-product.sqlite3")) -RedirectStandardOutput "$env:RUNNER_TEMP/manager-$n.out" -RedirectStandardError "$env:RUNNER_TEMP/manager-$n.err"
    $clock = [Diagnostics.Stopwatch]::StartNew()
    function Wait-Http([string]$Uri,[scriptblock]$Predicate,[int]$Seconds=180) {
      $c = [Diagnostics.Stopwatch]::StartNew()
      while ($c.Elapsed.TotalSeconds -lt $Seconds) {
        if ($manager -and $manager.HasExited) { throw "Source Manager exited: $($manager.ExitCode)" }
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
    $meta.setup_seconds = $clock.Elapsed.TotalSeconds
    $all = Get-CimInstance Win32_Process
    $roleProcs = @($all | Where-Object { $_.CommandLine -match 'plasma_server\.mock_fleet_role.+--fleet-size 8' -and $_.CommandLine -like "*pal-state-$n*" })
    $roleProcs = @($roleProcs | Where-Object { $_.ProcessId -notin @($roleProcs.ParentProcessId) })
    if ($roleProcs.Count -ne 3) { throw "Expected three shared role workers, observed $($roleProcs.Count)" }
    $managerLeaf = @($all | Where-Object { $_.ParentProcessId -eq $manager.Id -and $_.CommandLine -like "*windows_manager.py*" })
    $managerPid = if ($managerLeaf.Count -eq 1) { [int]$managerLeaf[0].ProcessId } else { [int]$manager.Id }
    $pids = [ordered]@{manager=$managerPid; launcher=$manager.Id}
    foreach ($r in $roleProcs) { if ($r.CommandLine -match '--role (\w+)') { $pids[$Matches[1]] = [int]$r.ProcessId } }
    $meta.pids = $pids
    # Fail-closed single-variable check: the gateway role (and only it) recorded the arm's
    # listen() backlog on all 8 listeners.
    $lc = [Diagnostics.Stopwatch]::StartNew()
    do {
      $listen = @(Get-ChildItem "$sd/listen" -Filter 'gateway-listen-*.jsonl' | ForEach-Object { Get-Content -LiteralPath $_.FullName } | ForEach-Object { $_ | ConvertFrom-Json })
      if ($listen.Count -ge 8) { break }
      Start-Sleep -Milliseconds 500
    } while ($lc.Elapsed.TotalSeconds -lt 30)
    $meta.listen_records = $listen
    $bad = @($listen | Where-Object { $_.listen_backlog -ne $Expect[$st.arm] -or $_.pid -ne $pids.gateway })
    if ($listen.Count -ne 8 -or $bad.Count -ne 0 -or @($listen | ForEach-Object { $_.listener -join ':' } | Sort-Object -Unique).Count -ne 8) {
      throw "BLOCKED: listen backlog verification failed for arm $($st.arm) (records $($listen.Count), mismatched $($bad.Count))"
    }
    $sampleCmd = "& '$kit/collect-a5.ps1' -ProcessId @($((@($pids.Values)) -join ',')) -Output '$sd/windows-perf.jsonl' -Seconds 900"
    $sampler = Start-Process -PassThru -FilePath $pwshExe -ArgumentList @('-NoProfile','-EncodedCommand',[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($sampleCmd)))
    Idle 'pre-workload' 15 $meta
    $roundNo = 0
    foreach ($pt in $st.plan) {
      for ($k = 1; $k -le $pt.rounds; $k++) {
        if ((Left) -lt ($RoundReserveMinutes + $StackTeardownMinutes)) { $meta.skipped += @("$($pt.kind) round $k/$($pt.rounds): time budget"); continue }
        if ($manager.HasExited -or -not (Get-Process -Id $managerPid -ErrorAction SilentlyContinue)) { throw "Source process did not survive before $($pt.kind) round $k" }
        $roundNo++
        Write-Host "A5 stack $n $tag $($pt.kind) round $k begin UTC $([DateTime]::UtcNow.ToString('o'))"
        $out = "$sd/api-$($pt.kind)-$k.json"
        $t0 = TcpStats
        $r = Invoke-Helper 'win_e1.py' @('low','--out',$out,'--rounds','1','--ppus',"$($pt.ppus)",'--sites','8','--kind',$pt.kind,'--first-round',"$roundNo")
        $t1 = TcpStats
        [ordered]@{round=$roundNo; kind=$pt.kind; before=$t0; after=$t1} | ConvertTo-Json -Compress -Depth 4 | Add-Content -Encoding utf8 "$sd/tcpstats-rounds.jsonl"
        if ($r.code -eq 2) { $meta.skipped += @("$($pt.kind) round ${k}: BLOCKED helper tool error"); continue }
        if (Test-Path $out) { $rounds += @(Get-Content -Raw $out | ConvertFrom-Json) }
        if ($r.code -eq 1) { throw "Natural failure in $($pt.kind) round $k (stack $n $tag); no rerun" }
      }
    }
    Idle 'post-workload' 10 $meta
    if ($st.burst) {
      if ((Left) -lt ($BurstReserveMinutes + $StackTeardownMinutes)) { $meta.skipped += @('burst cells: time budget') }
      else {
        $etwDone = @(Get-ChildItem $ev -Recurse -Filter "etw-$($st.arm)-by-id.json" -ErrorAction SilentlyContinue).Count -gt 0
        if (-not $etwDone) {
          # Kernel TCP/IP events around a short burst, once per arm; every step capped.
          $etl = "$env:RUNNER_TEMP/a5-$n.etl"
          $null = Invoke-Capped 'logman' @('stop','pal-a5-etw','-ets') 20 "$sd/etw-logman.txt"  # stale session guard
          $null = Invoke-Capped 'logman' @('start','pal-a5-etw','-p','Microsoft-Windows-TCPIP','0xffffffffffffffff','0x4','-o',(Arg $etl),'-max','64','-ets') 20 "$sd/etw-logman.txt"
          $null = Invoke-HelperCapped 'win_a5.py' @('burst','--out',(Arg "$sd/burst-etw.jsonl"),'--cells-out',(Arg "$sd/burst-etw-cells.jsonl"),'--reps','2','--tag','etw_','--max-seconds','35') 60 "$sd/burst-etw.log"
          $null = Invoke-Capped 'logman' @('stop','pal-a5-etw','-ets') 20 "$sd/etw-logman.txt"
          if (Test-Path -LiteralPath $etl) {
            $meta.etw_bytes = (Get-Item -LiteralPath $etl).Length
            $null = Invoke-Capped $pwshExe @('-NoProfile','-File',(Arg "$kit/etw-summary.ps1"),'-Etl',(Arg $etl),'-OutPrefix',(Arg "$sd/etw-$($st.arm)")) 120 "$sd/etw-summary.log"
          }
        }
        $null = Invoke-HelperCapped 'win_a5.py' @('burst','--out',(Arg "$sd/burst.jsonl"),'--cells-out',(Arg "$sd/burst-cells.jsonl"),'--reps','8','--max-seconds','120') 150 "$sd/burst.log"
      }
    }
  } catch {
    $firstFailure = "stack $n ($tag): $($_.Exception.Message)"
    $meta.failure = $firstFailure
    Write-Warning $firstFailure
  } finally {
    if ($st.burst -and $meta.Contains('failure')) { $null = Invoke-Capped 'logman' @('stop','pal-a5-etw','-ets') 20 "$sd/etw-logman.txt" }
    if ($st.mode -ne 'off') { $null = Invoke-HelperCapped 'win_e1.py' @('probe') 60 "$sd/probe.log" }
    $meta.probe_end = (Stamp)
    foreach ($p in @($sampler, $manager)) { Kill-Tree $p }
    Stop-StackProcesses "pal-state-$n"
    foreach ($f in @("manager-$n.err","manager-$n.out")) {
      $lp = "$env:RUNNER_TEMP/$f"
      if (Test-Path -LiteralPath $lp) {
        Select-String -LiteralPath $lp -Pattern 'PLASMA_M0 ' | ForEach-Object { $_.Line } | Add-Content -Encoding utf8 "$sd/m0.log"
        Select-String -LiteralPath $lp -Pattern 'PAL01_A5_DIAG' | ForEach-Object { $_.Line } | Add-Content -Encoding utf8 "$sd/a5-diag.log"
        if ($meta.failure) { Get-Content -LiteralPath $lp -Tail 300 | Set-Content -Encoding utf8 "$sd/$f.tail" }
      }
    }
    ConvertTo-Json -InputObject @($rounds) -Depth 6 | Set-Content -Encoding utf8 "$sd/rounds.json"
    $meta | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 "$sd/meta.json"
    Clear-Diag
  }
  $ran += @($tag)
  if ($firstFailure) { break }
}
@{first_failure=$firstFailure; stacks_planned=@($Stacks | ForEach-Object { "b$($_.block)-$($_.mode)-$($_.arm)" }); stacks_run=$ran;
  cap_errors=@($CapErrors); script_minutes=$jobClock.Elapsed.TotalMinutes} | ConvertTo-Json -Depth 4 | Set-Content -Encoding utf8 "$ev/a5-summary.json"
if ($firstFailure) { Write-Warning "A5 stopped at first natural failure: $firstFailure"; exit 3 }
exit 0
