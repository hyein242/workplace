# [v10: 에이전트 1.0.14 + MCP 1.0.27] 틈플 운영 엔드포인트로 cases_v9.json의 39개 질문을 보내고 결과를 results_endpoint_v10.jsonl에 저장한다.
# 사용법: 이 파일과 cases_v9.json을 같은 폴더에 두고, PowerShell에서 그 폴더로 이동한 뒤
#   powershell -ExecutionPolicy Bypass -File .\run_endpoint_v10.ps1
# API 키는 입력할 때 화면에 보이지 않고, 파일에도 저장되지 않는다.

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cases = (Get-Content -Raw -Encoding UTF8 (Join-Path $here "cases_v9.json") | ConvertFrom-Json).cases
$out = Join-Path $here "results_endpoint_v10.jsonl"
if (Test-Path $out) { Remove-Item $out }

$default = "https://teumple-1f884d.agent.be-myagent.ai/agent/v1/run"
$u = Read-Host "호출 주소를 붙여 넣고 엔터 (그냥 엔터 = $default)"
if ([string]::IsNullOrWhiteSpace($u)) { $u = $default }
Write-Host "호출 주소: $u"
$sec = Read-Host "API 키를 붙여 넣고 엔터 (화면에 보이지 않아요)" -AsSecureString
$k = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
$h = @{ "x-api-key" = $k }
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Send-Query($q, $sid) {
  $b = @{ input_value = $q }
  if ($sid) { $b.session_id = $sid }
  $bytes = [Text.Encoding]::UTF8.GetBytes(($b | ConvertTo-Json -Compress))
  for ($try = 1; $try -le 6; $try++) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $raw = $null; $err = $null
    try {
      $r = Invoke-WebRequest -Uri $u -Method Post -Headers $h -UseBasicParsing `
        -ContentType "application/json; charset=utf-8" -Body $bytes -TimeoutSec 180
      $raw = [Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())   # 한글이 깨지지 않게 UTF-8로 읽는다
    } catch { $err = $_.Exception.Message }
    $sw.Stop()
    # 세션 한도(키 하나에 동시 2개)에 걸리면 1분 기다렸다 다시 보낸다
    if ($raw -and $raw.Contains("새 작업 공간을 만들 수 없습니다")) {
      Write-Host "  세션 한도 안내를 받아 60초 기다립니다 ($try/6)"
      Start-Sleep -Seconds 60
      continue
    }
    return @{ raw = $raw; err = $err; sec = [math]::Round($sw.Elapsed.TotalSeconds, 1); tries = $try }
  }
  return @{ raw = $raw; err = "세션 한도로 6번 모두 거절됨"; sec = 0; tries = 6 }
}

function Save($id, $run, $q, $res) {
  $sid = $null
  if ($res.raw) { try { $sid = ($res.raw | ConvertFrom-Json).session_id } catch {} }
  $rec = [ordered]@{ id = $id; run = $run; query = $q; asked_at = (Get-Date -Format "yyyy-MM-dd HH:mm:ss");
                     seconds = $res.sec; tries = $res.tries; error = $res.err; session_id = $sid; raw = $res.raw }
  [IO.File]::AppendAllText($out, ($rec | ConvertTo-Json -Compress -Depth 5) + "`n", $utf8)
  Write-Host ("{0} run{1}  {2}초  {3}" -f $id, $run, $res.sec, $(if ($res.err) { "오류: " + $res.err } else { "OK" }))
  return $sid
}

$sessions = @{}
foreach ($c in $cases) {
  $times = if ($c.repeat) { [int]$c.repeat } else { 1 }
  for ($i = 1; $i -le $times; $i++) {
    $sid = $null
    if ($c.after) { $sid = $sessions[$c.after] }      # 후속 질문은 앞 질문의 세션으로 이어 보낸다
    $res = Send-Query $c.query $sid
    $got = Save $c.id $i $c.query $res
    if ($got) { $sessions[$c.id] = $got }
  }
}
$k = $null

# ---- 요약: 응답 시간, 오류, 자동 판정(check가 있는 질문) ----
function Get-Text($line) {
  try {
    $rec = $line | ConvertFrom-Json
    if (-not $rec.raw) { return $null }
    return (($rec.raw | ConvertFrom-Json).outputs[0].outputs[0].results.message.data.text)
  } catch { return $null }
}
$lines = Get-Content -Encoding UTF8 $out
$secs = @(); $errs = 0; $pass = 0; $fail = 0
Write-Host "`n===== 요약 ====="
foreach ($line in $lines) {
  $rec = $line | ConvertFrom-Json
  if ($rec.error) { $errs++ } else { $secs += [double]$rec.seconds }
  $case = $cases | Where-Object { $_.id -eq $rec.id } | Select-Object -First 1
  if (-not $case.check) { continue }
  $t = Get-Text $line
  $ok = $true; $why = @()
  if (-not $t) { $ok = $false; $why += "응답 없음" }
  else {
    foreach ($w in @($case.check.contains)) { if ($w -and -not $t.Contains($w)) { $ok = $false; $why += "'$w' 없음" } }
    # 장소 이름 검사는 추천 제목 줄("### 1. 장소명", "1. 장소명")에서만 한다 (안내 문장에 "카멜커피는 뺐어요"처럼 나와도 실패로 보지 않게)
    $target = $t
    if ($case.check.titles_only) {
      $target = (($t -split "`n") | Where-Object { $_ -match '^\s*(#+\s*)?\d+\.\s' }) -join "`n"
    }
    foreach ($w in @($case.check.not_contains)) { if ($w -and $target.Contains($w)) { $ok = $false; $why += "'$w' 있음" } }
    if ($case.check.all_titles_marked) {
      $titles = ($t -split "`n") | Where-Object { $_ -match '^\s*(#+\s*)?\d+\.\s' }
      foreach ($line2 in $titles) {
        if (-not ($line2.Contains([char]::ConvertFromUtf32(0x1F7E2)) -or $line2.Contains([char]::ConvertFromUtf32(0x1F7E1)) -or $line2.Contains([char]::ConvertFromUtf32(0x26AA)))) {
          $ok = $false; $why += ("신뢰도 표시 없음: " + $line2.Trim())
        }
      }
    }
    if ($case.check.max_walk) {
      foreach ($m in [regex]::Matches($t, '도보 (\d+)분')) {
        if ([int]$m.Groups[1].Value -gt [int]$case.check.max_walk) { $ok = $false; $why += ("도보 " + $m.Groups[1].Value + "분") }
      }
    }
  }
  if ($ok) { $pass++; Write-Host ("  통과  {0} run{1}" -f $rec.id, $rec.run) }
  else { $fail++; Write-Host ("  실패  {0} run{1}: {2}" -f $rec.id, $rec.run, ($why -join ", ")) }
}
if ($secs.Count -gt 0) {
  $avg = [math]::Round(($secs | Measure-Object -Average).Average, 1)
  $max = ($secs | Measure-Object -Maximum).Maximum
  Write-Host ("호출 {0}회, 오류 {1}회, 평균 {2}초, 최대 {3}초" -f $lines.Count, $errs, $avg, $max)
}
Write-Host ("자동 판정: 통과 {0} / 실패 {1} (나머지 질문은 Claude가 채점)" -f $pass, $fail)
Write-Host "`n끝났어요. results_endpoint_v10.jsonl 파일을 Claude에게 보내 주세요. (키는 파일에 들어 있지 않아요)"
