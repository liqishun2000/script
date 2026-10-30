param(
    [string]$Python = "python",
    [string]$PlatformTools = "",
    [string]$Scrcpy = "",
    [string]$JavaHome = "",
    [string]$Apktool = "",
    [string]$BuildTools = ""
)

$ErrorActionPreference = "Stop"
$repoDir = Split-Path -Parent $PSScriptRoot
$stageDir = Join-Path $PSScriptRoot "build\toolbox-runtime"
$distDir = Join-Path $PSScriptRoot "dist"
$oldRuntime = $env:ANDROID_TOOLBOX_RUNTIME

Push-Location -LiteralPath $repoDir
try {
    & $Python -c "import struct, PyInstaller, PySide6; assert struct.calcsize('P') == 8, '64-bit Python required'; assert PyInstaller.__version__ == '6.22.2'; assert PySide6.__version__ == '6.11.2'"
    if ($LASTEXITCODE -ne 0) {
        throw "Install the pinned build dependencies: $Python -m pip install -r android/toolbox/requirements-build.txt"
    }
    $prepare = @("-m", "android.toolbox.build_support", "--staging", $stageDir)
    foreach ($item in @(
        @("--platform-tools", $PlatformTools), @("--scrcpy", $Scrcpy),
        @("--java-home", $JavaHome), @("--apktool", $Apktool), @("--build-tools", $BuildTools)
    )) {
        if ($item[1]) { $prepare += $item }
    }
    & $Python @prepare
    if ($LASTEXITCODE -ne 0) { throw "Runtime preparation failed." }

    $env:ANDROID_TOOLBOX_RUNTIME = $stageDir
    & $Python -m PyInstaller --noconfirm --clean --distpath $distDir --workpath (Join-Path $PSScriptRoot "build\toolbox") (Join-Path $PSScriptRoot "toolbox\AndroidToolbox.spec")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }

    $output = Join-Path $distDir "AndroidToolbox.exe"
    $hash = (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText((Join-Path $distDir "AndroidToolbox.exe.sha256"), "$hash  AndroidToolbox.exe`r`n", [Text.UTF8Encoding]::new($false))
    Copy-Item -LiteralPath (Join-Path $stageDir "runtime\manifest.json") -Destination (Join-Path $distDir "AndroidToolbox.runtime.json") -Force
    Write-Output "Built: $output"
    Write-Output "Size: $((Get-Item -LiteralPath $output).Length) bytes"
    Write-Output "SHA256: $hash"
}
finally {
    $env:ANDROID_TOOLBOX_RUNTIME = $oldRuntime
    Pop-Location
}
