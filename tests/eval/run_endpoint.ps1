# 틈플 운영 엔드포인트로 cases_v4.json의 30개 질문을 보내고 결과를 results_endpoint.jsonl에 저장한다.
# 사용법: 이 파일과 cases_v4.json을 같은 폴더에 두고, PowerShell에서 그 폴더로 이동한 뒤
#   powershell -ExecutionPolicy Bypass -File .\run_endpoint.ps1
# API 키는 입력할 때 화면에 보이지 않고, 파일에도 저장되지 않는다.

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$cases = (Get-Content -Raw -Encoding UTF8 (Join-Path $here "cases_v4.json") | ConvertFrom-Json).cases
$out = Join-Path $here "results_endpoint.jsonl"
if (Test-Path $out) { Remove-Item $out }

$u = Read-Host "호출 주소(…/agent/v1/run)를 붙여 넣고 엔터"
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
Write-Host "`n끝났어요. results_endpoint.jsonl 파일을 Claude에게 보내 주세요. (키는 파일에 들어 있지 않아요)"
