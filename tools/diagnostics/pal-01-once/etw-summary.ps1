# PAL-01 A5: summarize one Microsoft-Windows-TCPIP ETW capture (run under the harness cap).
# Output: event counts by Id + one sample message per Id, and up to 3000 rows whose message
# mentions reset / backlog / SYN / retransmit / reject / refuse / connect fail.
param([Parameter(Mandatory)][string]$Etl, [Parameter(Mandatory)][string]$OutPrefix)
$ErrorActionPreference = "Stop"
$events = @(Get-WinEvent -Path $Etl -Oldest -MaxEvents 200000 -ErrorAction Stop)
$byId = $events | Group-Object Id | Sort-Object Count -Descending | ForEach-Object {
    $m = "$($_.Group[0].Message)"; if ($m.Length -gt 400) { $m = $m.Substring(0, 400) }
    [ordered]@{id=[int]$_.Name; count=$_.Count; task="$($_.Group[0].TaskDisplayName)"; opcode="$($_.Group[0].OpcodeDisplayName)"; sample=$m} }
[ordered]@{etl=$Etl; events=$events.Count; by_id=@($byId)} | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 "$OutPrefix-by-id.json"
$pat = 'reset|backlog|SYN|retransmi|reject|refus|fail|drop'
$events | Where-Object { "$($_.Message)" -match $pat } | Select-Object -First 3000 |
  ForEach-Object { [ordered]@{t=$_.TimeCreated.ToString('o'); id=$_.Id; pid=$_.ProcessId; msg=("$($_.Message)" -replace '\s+', ' ')} |
  ConvertTo-Json -Compress } | Set-Content -Encoding utf8 "$OutPrefix-matches.jsonl"
