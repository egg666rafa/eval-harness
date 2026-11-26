param(
  [Parameter(Mandatory)][string]$Label,
  [Parameter(Mandatory)][string]$DevelopmentExport,
  [Parameter(Mandatory)][string]$Credential,
  [string]$Executor='evalharness-official-low-executor:20261125'
)
$ErrorActionPreference='Stop'
$repo=$PSScriptRoot
$root=(Resolve-Path -LiteralPath (Join-Path $repo 'tmp/eval-harness')).Path
$py=Join-Path $repo '.venv/Scripts/python.exe'
$pinDigest='sha256:5b10f432ef3da1b8d4c7eb6c487f2f5a8f096bc91145e68878dd4a5019afde11'
$pin="alpine:3.23.4@$pinDigest"
$pinArchive="alpine@$pinDigest"
$sidecar='harbor-prebuilt:harbor-docker-egress-control-sidecar--9af3dc172792cee8'
if($Label -notmatch '^[a-z0-9-]+$'){throw 'Invalid batch label'}
$checkKey="official-low-r1-preflight-$Label"
$liveKey="official-low-r1-live-$Label"
if((Test-Path -LiteralPath (Join-Path $root $checkKey)) -or (Test-Path -LiteralPath (Join-Path $root $liveKey))){throw 'Both directory names must be new'}
if((docker image inspect $pinArchive --format '{{.Id}}') -ne $pinDigest){throw 'Host does not have the pinned Harbor probe'}
function DockerChecked { $o=& docker @args; if($LASTEXITCODE){throw "Docker command failed: $($args[0])"}; @($o) }
function Init-Run($key,$controls,$sourceCode){
  $base=Join-Path $root $key
  $run=Join-Path $base 'run'
  $package=Join-Path $base 'standalone/eval_harness'
  New-Item -ItemType Directory -Path $run,$package | Out-Null
  $a=@(); if($controls){$a+= '--controls'}
  Push-Location -LiteralPath $repo
  try { & $py -X utf8 -m stage_eval_harness_low_round --calibration $DevelopmentExport --out $run @a; if($LASTEXITCODE){throw 'Staging failed'} } finally {Pop-Location}
  Copy-Item -LiteralPath ((Get-ChildItem -LiteralPath $sourceCode -File | Where-Object {$_.Extension -in '.py','.sh'}).FullName) -Destination $package
  foreach($v in 'graph','socket'){DockerChecked volume create --label "evalharness.outer=$key" "$key-$v" | Out-Null}
  $daemon="$key-daemon"
  DockerChecked run -d --name $daemon --label "evalharness.outer=$key" --privileged --network none --mount "type=volume,src=$key-graph,dst=/var/lib/docker" --mount "type=volume,src=$key-socket,dst=/control" --mount "type=bind,src=$run,dst=/work/$key" -e DOCKER_TLS_CERTDIR= docker:28.5.2-dind dockerd -H unix:///control/docker.sock --feature containerd-snapshotter=true | Out-Null
  $inner=@('exec',$daemon,'docker','-H','unix:///control/docker.sock')
  $ok=$false
  foreach($i in 1..30){$ok=(& docker @inner info --format '{{.Driver}}' 2>$null) -eq 'overlayfs'; if($ok){break}; Start-Sleep -Seconds 1}
  if(!$ok){throw 'Nested containerd store failed to start'}
  $images=@((Get-Content -Raw -LiteralPath (Join-Path $run 'manifest.json')|ConvertFrom-Json).images.PSObject.Properties.Name)+@($sidecar,$pinArchive)
  docker image save @images | docker exec -i $daemon docker -H unix:///control/docker.sock load
  if($LASTEXITCODE){throw 'Failed to import locked local images'}
  DockerChecked exec $daemon ctr --address /var/run/docker/containerd/containerd.sock --namespace moby images tag "moby-dangling@$pinDigest" "docker.io/library/alpine@$pinDigest" | Out-Null
  foreach($ref in @($sidecar,$pin)){
    $hostRef=if($ref -eq $pin){$pinArchive}else{$ref}
    $h=DockerChecked image inspect $hostRef --format '{{.Id}}'
    $i=DockerChecked @inner image inspect $ref --format '{{.Id}}'
    if($h -ne $i){throw 'Support image drift'}
  }
  DockerChecked @inner run --pull never --rm --network none $pin sh -c 'if [ ! -f /proc/config.gz ]; then exit 0; fi; zcat /proc/config.gz 2>/dev/null | grep -qE "^CONFIG_NFT_FIB_INET=[ym]"' | Out-Null
  $support=[ordered]@{}; foreach($ref in @($pin,$sidecar)){$support[$ref]=[string](DockerChecked @inner image inspect $ref --format '{{.Id}}')}
  $support | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $run 'support-images.json') -Encoding utf8NoBOM
}
function Remove-Owned($key){
  $base=Join-Path $root $key
  $daemon="$key-daemon"
  $runner="$key-runner"
  $inner=@('exec',$daemon,'docker','-H','unix:///control/docker.sock')
  $inside=[ordered]@{containers=@(DockerChecked @inner ps -aq);networks=@(DockerChecked @inner network ls --format '{{.Name}}' | Where-Object {$_ -notin @('bridge','host','none')});volumes=@(DockerChecked @inner volume ls -q)}
  $filter="label=evalharness.outer=$key"
  $owned=@(DockerChecked ps -a --filter $filter --format '{{.Names}}')
  if($daemon -notin $owned -or @($owned | Where-Object {$_ -notin @($daemon,$runner)}).Count){throw 'Unexpected ownership during cleanup'}
  if($runner -in $owned){if([string](DockerChecked inspect $runner --format '{{.State.Running}}') -ne 'false'){throw 'Runner still executing'}; DockerChecked rm $runner | Out-Null}
  $volumes=@(DockerChecked volume ls --filter $filter --format '{{.Name}}')
  if($volumes.Count -ne 2 -or @($volumes | Where-Object {$_ -notin @("$key-graph","$key-socket")}).Count){throw 'Unexpected owned volumes'}
  DockerChecked stop --timeout 15 $daemon | Out-Null
  DockerChecked rm $daemon | Out-Null
  DockerChecked volume rm @volumes | Out-Null
  $outside=[ordered]@{containers=@(DockerChecked ps -aq --filter $filter);networks=@(DockerChecked network ls -q --filter $filter);volumes=@(DockerChecked volume ls -q --filter $filter)}
  [ordered]@{scope=$key;inner_before_disposal=$inside;outer_after_disposal=$outside;builtin_networks_excluded=@('bridge','host','none');checked_at_utc=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $base 'cleanup-receipt.json') -Encoding utf8NoBOM
  if(@($inside.containers+$inside.networks+$inside.volumes+$outside.containers+$outside.networks+$outside.volumes).Count){throw 'Docker residue detected'}
}
$pre=Join-Path $root $checkKey
$live=Join-Path $root $liveKey
$launcher=Join-Path $PSScriptRoot 'run_eval_harness_low_isolated.ps1'
try {
  Init-Run $checkKey $true (Join-Path $PSScriptRoot 'eval_harness')
  & $launcher -Phase admit -StageRoot $pre -Executor $Executor
  if($LASTEXITCODE){throw 'Zero-token admission failed; no credential was mounted'}
} finally {
  if((docker ps --filter "name=^/$checkKey-daemon$" --format '{{.Names}}') -eq "$checkKey-daemon"){Remove-Owned $checkKey}
}
$receipt=Join-Path $pre 'run/admission-pass.json'
$passed=Get-Content -Raw -LiteralPath $receipt | ConvertFrom-Json
if($passed.status -ne 'PASS' -or $passed.null_valid -ne 12 -or $passed.oracle.Count -ne 3 -or !(Test-Path -LiteralPath (Join-Path $pre 'cleanup-receipt.json'))){throw 'Admission or cleanup receipt invalid'}
try {
  Init-Run $liveKey $false (Join-Path $pre 'standalone/eval_harness')
  Copy-Item -LiteralPath $receipt -Destination (Join-Path $live 'run/isolated-admission-receipt.json')
  & $launcher -Phase live -StageRoot $live -Executor $Executor -Credential $Credential
  if($LASTEXITCODE){throw 'Live run stopped; never replay the same directory'}
} finally {
  if((docker ps --filter "name=^/$liveKey-daemon$" --format '{{.Names}}') -eq "$liveKey-daemon"){Remove-Owned $liveKey}
}
