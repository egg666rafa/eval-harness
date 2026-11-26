param(
    [Parameter(Mandatory)][string]$StageRoot,
    [ValidateSet('admit','live','rsi-fixture','rsi-paired')][string]$Phase='admit',
    [string]$Credential,
    [string]$Payload,
    [string]$WalletDir,
    [string]$Executor = 'evalharness-official-low-executor:20261125'
)
$ErrorActionPreference='Stop'
$stage=(Resolve-Path -LiteralPath $StageRoot).Path
$key=Split-Path -Leaf $stage
if ($key -notmatch '^official-low-r1-[a-z0-9-]+$') { throw 'Unexpected isolated run name' }
$root=Join-Path $stage 'run'
$code=Join-Path $stage 'standalone'
$daemon="$key-daemon"
$runner="$key-runner"
$sock="$key-socket"
$guest="/work/$key"
$fixed=@('tasks','scb-graders','verifier-cache','nginx-packages','manifest.json','parity.json','scb-index.json','support-images.json')
$network=@()
$rsi=$Phase -in @('rsi-fixture','rsi-paired')
$paid=$Phase -in @('live','rsi-paired')
if ($Phase -eq 'admit'){
  if ($Credential){throw 'Admission runner must not mount credentials'} 
  $fixed+=@('oracle-tasks','legacy-ctrf','scb-controls','control-index.json')
  $network=@('--network','none')
} else {
  if ($paid -ne [bool]$Credential){throw 'Paid phases require credentials and fixtures forbid them'}
  $fixed+=@('isolated-admission-receipt.json')
}
if (Test-Path -LiteralPath (Join-Path $root 'live-manifest.json')) { throw 'Never replay a paid launch' }
$mount=@('--mount',"type=bind,source=$root,target=$guest",'--mount',"type=bind,source=$code,target=/opt/standalone,readonly",
         '--mount',"type=volume,source=$sock,target=/control,readonly")
if ($paid){ $mount+=@('--mount',"type=bind,source=$Credential,target=/secrets/official.json,readonly") }
if ($rsi){
  $Payload=(Resolve-Path -LiteralPath $Payload).Path
  $mount+=@('--mount',"type=bind,source=$Payload,target=/opt/rsi-runtime,readonly")
  if($paid){
    $WalletDir=(Resolve-Path -LiteralPath $WalletDir).Path
    if(!(Test-Path -LiteralPath (Join-Path $WalletDir 'spend.sqlite') -PathType Leaf)){throw 'Shared wallet must already exist'}
    $mount+=@('--mount',"type=bind,source=$WalletDir,target=/rsi-budget")
  } else {$network=@('--network','none')}
} elseif ($Payload -or $WalletDir){throw 'Unexpected RSI parameters'}
foreach ($n in $fixed){ $mount+=@('--mount',"type=bind,source=$(Join-Path $root $n),target=$guest/$n,readonly") }
$id=docker create --name $runner --label "evalharness.outer=$key" --cap-drop ALL --security-opt no-new-privileges --read-only `
      --tmpfs /tmp:rw,nosuid,size=512m --env DOCKER_HOST=unix:///control/docker.sock --env HOME=/tmp `
      --env LITELLM_LOCAL_MODEL_COST_MAP=True --env HF_HUB_OFFLINE=1 --env OTEL_SDK_DISABLED=true `
      @network @mount $Executor sh /opt/standalone/eval_harness/run_isolated.sh $guest $Phase
if($LASTEXITCODE){throw 'Unable to create isolated runner'}
$outer=(docker inspect $runner $daemon | ConvertFrom-Json)
if($LASTEXITCODE -or $outer.Count -ne 2){throw 'Failed to inspect runner/daemon'}
$runnerMounts=@($outer[0].Mounts)
$expected=@($guest,'/opt/standalone','/control')+@($fixed | ForEach-Object {"$guest/$_"})
if ($rsi){$expected+='/opt/rsi-runtime'; if($paid){$expected+='/rsi-budget'}}
if ($paid){ $expected+='/secrets/official.json' } elseif ($outer[0].HostConfig.NetworkMode -ne 'none'){throw 'Admission runner must not access any network'}
if($runnerMounts.Count -ne $expected.Count -or @($runnerMounts | Where-Object {$_.Destination -notin $expected}).Count -or
   @($runnerMounts | Where-Object {$_.RW -and $_.Destination -ne $guest -and !($Phase -eq 'rsi-paired' -and $_.Destination -eq '/rsi-budget')}).Count -or $outer[0].HostConfig.Privileged){
  throw 'Unexpected executor mount table or privilege'
}
$innerMounts=@($outer[1].Mounts)
if($innerMounts.Count -ne 3 -or @($innerMounts | Where-Object {$_.Destination -notin @('/var/lib/docker','/control',$guest)}).Count -or
   $outer[1].HostConfig.NetworkMode -ne 'none' -or @($innerMounts | Where-Object {$_.Type -eq 'bind'}).Count -ne 1){
  throw 'Unexpected nested daemon mount table or network'
}
[ordered]@{
  phase=$Phase; executor_network=$outer[0].HostConfig.NetworkMode
  dedicated_nested_engine=$true; nested_daemon_network='none'; host_docker_socket_mounted=$false
  repository_or_full_pool_mounted=$false; full_pool_selector_invoked=$false; prior_run_writable_or_mounted=$false
  executor_image=$outer[0].Image; daemon_image=$outer[1].Image; executor_privileged=$false
  executor_mounts=@($runnerMounts | Select-Object Type,Destination,RW,Name)
  daemon_mounts=@($innerMounts | Select-Object Type,Destination,RW,Name)
} | ConvertTo-Json -Depth 7 | Set-Content -LiteralPath (Join-Path $root 'physical-isolation.json') -Encoding utf8NoBOM
& docker start -a $runner
$status=$LASTEXITCODE
(docker inspect $runner --format '{{json .State}}') | Set-Content -LiteralPath (Join-Path $stage 'executor-exit.json') -Encoding utf8NoBOM
exit $status
