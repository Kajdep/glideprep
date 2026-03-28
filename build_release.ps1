$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$marketingVersion = "1.0.2"
$appxVersion = "1.0.2.0"

python .\create_assets.py

if (-not (Test-Path ".\\ffmpeg\\bin\\ffmpeg.exe")) {
    throw "Bundled FFmpeg not found at .\\ffmpeg\\bin\\ffmpeg.exe"
}

Remove-Item ".\\build", ".\\dist", ".\\release" -Recurse -Force -ErrorAction SilentlyContinue

pyinstaller --noconfirm --clean .\glideprep.spec

$releaseRoot = Join-Path $root "release"
$itchRoot = Join-Path $releaseRoot "itch-win64"
New-Item -ItemType Directory -Force -Path $itchRoot | Out-Null

Copy-Item ".\\dist\\GlidePrep.exe" $itchRoot
Copy-Item ".\\release-assets\\.itch.toml" $itchRoot
Copy-Item ".\\release-assets\\GlidePrep User Manual.txt" $itchRoot
Copy-Item ".\\PRIVACY_POLICY.md" $itchRoot
Copy-Item ".\\LICENSES.txt" $itchRoot
Copy-Item ".\\ffmpeg\\LICENSE.txt" (Join-Path $itchRoot "FFMPEG-LICENSE.txt")

$itchZip = Join-Path $releaseRoot "GlidePrep-$marketingVersion-itch-win64.zip"
if (Test-Path $itchZip) { Remove-Item $itchZip -Force }
Compress-Archive -Path (Join-Path $itchRoot "*") -DestinationPath $itchZip

$sdkRoot = "C:\Program Files (x86)\Windows Kits\10\bin\10.0.19041.0\x64"
$makePri = Join-Path $sdkRoot "makepri.exe"
$makeAppx = Join-Path $sdkRoot "makeappx.exe"
if (-not (Test-Path $makePri)) { throw "makepri.exe not found at $makePri" }
if (-not (Test-Path $makeAppx)) { throw "makeappx.exe not found at $makeAppx" }

$appxStage = Join-Path $releaseRoot "appx-stage"
New-Item -ItemType Directory -Force -Path $appxStage | Out-Null
Copy-Item ".\\dist\\GlidePrep.exe" $appxStage
Copy-Item ".\\appx\\AppxManifest.xml" $appxStage
Copy-Item ".\\StoreLogo.png" $appxStage
Copy-Item ".\\Square44x44Logo.png" $appxStage
Copy-Item ".\\Square71x71Logo.png" $appxStage
Copy-Item ".\\Square150x150Logo.png" $appxStage
Copy-Item ".\\Square310x310Logo.png" $appxStage
Copy-Item ".\\Wide310x150Logo.png" $appxStage
Copy-Item ".\\SplashScreen.png" $appxStage
Copy-Item ".\\LargeTile.png" $appxStage

$priConfig = Join-Path $appxStage "priconfig.xml"
& $makePri createconfig /cf $priConfig /dq "lang-en-US_scale-100" /pv 10.0.0 /o
if ($LASTEXITCODE -ne 0) { throw "makepri createconfig failed with exit code $LASTEXITCODE" }

& $makePri new /pr $appxStage /cf $priConfig /mn (Join-Path $appxStage "AppxManifest.xml") /of (Join-Path $appxStage "resources.pri")
if ($LASTEXITCODE -ne 0) { throw "makepri failed with exit code $LASTEXITCODE" }

$appxDest = Join-Path $releaseRoot "GlidePrep-$marketingVersion.appx"
if (Test-Path $appxDest) { Remove-Item $appxDest -Force }
& $makeAppx pack /d $appxStage /p $appxDest /o
if ($LASTEXITCODE -ne 0) { throw "makeappx failed with exit code $LASTEXITCODE" }

$bundleStage = Join-Path $releaseRoot "bundle-stage"
New-Item -ItemType Directory -Force -Path $bundleStage | Out-Null
Copy-Item $appxDest $bundleStage

$appxBundleDest = Join-Path $releaseRoot "GlidePrep-$marketingVersion.appxbundle"
if (Test-Path $appxBundleDest) { Remove-Item $appxBundleDest -Force }
& $makeAppx bundle /d $bundleStage /p $appxBundleDest /bv $appxVersion /o
if ($LASTEXITCODE -ne 0) { throw "makeappx bundle failed with exit code $LASTEXITCODE" }

$appxUpload = Join-Path $releaseRoot "GlidePrep-$marketingVersion.appxupload"
if (Test-Path $appxUpload) { Remove-Item $appxUpload -Force }
$appxUploadZip = Join-Path $releaseRoot "GlidePrep-$marketingVersion-appxupload.zip"
if (Test-Path $appxUploadZip) { Remove-Item $appxUploadZip -Force }
Compress-Archive -Path $appxBundleDest -DestinationPath $appxUploadZip
Move-Item $appxUploadZip $appxUpload

Write-Host ""
Write-Host "Release artifacts created:"
Write-Host "  itch folder:  $itchRoot"
Write-Host "  itch zip:     $itchZip"
Write-Host "  appx:         $appxDest"
Write-Host "  appxbundle:   $appxBundleDest"
Write-Host "  appxupload:   $appxUpload"
