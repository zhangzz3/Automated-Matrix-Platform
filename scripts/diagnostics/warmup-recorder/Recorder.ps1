[CmdletBinding()]
param([switch]$SmokeTest)
. (Join-Path $PSScriptRoot 'Core.ps1')
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$script:Session=$null; $script:Collector=$null; $script:FinishHandled=$false
$script:Exported=$null
$form=New-Object Windows.Forms.Form
$form.Text='养号故障现场记录器 1.0（独立工具）'; $form.ClientSize=New-Object Drawing.Size(710,525)
$form.StartPosition='CenterScreen'; $form.FormBorderStyle='FixedDialog'; $form.MaximizeBox=$false
$form.Font=New-Object Drawing.Font('Microsoft YaHei UI',9)
function Add-Label($Text,$X,$Y,$Width=660,$Height=24) {
    $control=New-Object Windows.Forms.Label; $control.Text=$Text; $control.Location=New-Object Drawing.Point($X,$Y); $control.Size=New-Object Drawing.Size($Width,$Height); $form.Controls.Add($control); return $control
}
function Add-Button($Text,$X,$Y,$Width=155) {
    $control=New-Object Windows.Forms.Button; $control.Text=$Text; $control.Location=New-Object Drawing.Point($X,$Y); $control.Size=New-Object Drawing.Size($Width,36); $form.Controls.Add($control); return $control
}
function Add-TextBox($X,$Y,$Width) {
    $control=New-Object Windows.Forms.TextBox; $control.Location=New-Object Drawing.Point($X,$Y); $control.Size=New-Object Drawing.Size($Width,25); $form.Controls.Add($control); return $control
}
[void](Add-Label '不删数据、不重启服务、不上传。请先开始记录，再正常操作旧版软件。' 20 18)
[void](Add-Label '记录时长（分钟）' 20 56 145)
$duration=New-Object Windows.Forms.NumericUpDown; $duration.Minimum=1; $duration.Maximum=60; $duration.Value=30
$duration.Location=New-Object Drawing.Point(165,54); $duration.Width=75; $form.Controls.Add($duration)
[void](Add-Label '后端端口（0=自动识别）' 285 56 195)
$port=New-Object Windows.Forms.NumericUpDown; $port.Minimum=0; $port.Maximum=65535; $port.Value=0
$port.Location=New-Object Drawing.Point(495,54); $port.Width=100; $form.Controls.Add($port)
[void](Add-Label '安装目录（可选，自动识别不到时填写）' 20 95)
$install=Add-TextBox 20 122 560
$chooseInstall=Add-Button '选择…' 590 118 95
[void](Add-Label '数据目录（可选：选择软件的 data 文件夹，不要选择账号文件）' 20 163)
$data=Add-TextBox 20 190 560
$chooseData=Add-Button '选择…' 590 186 95
$start=Add-Button '① 开始记录' 20 237
$mark=Add-Button '② 刚才发生故障' 190 237
$stop=Add-Button '③ 停止并导出' 360 237
$preview=Add-Button '查看本地报告' 530 237
$mark.Enabled=$false; $stop.Enabled=$false; $preview.Enabled=$false
$state=Add-Label '尚未开始。首次初始化和读取文件哈希可能需要数秒。' 20 291 665 48
$output=Add-TextBox 20 348 665; $output.ReadOnly=$true
$note=Add-Label "导出包仅含指标和重建后的故障事件，不复制原始日志或账号数据。`r`n接口超时只能说明未及时响应，不能直接确定卡在哪一行。`r`n权限不足或计数器不可用会记为缺失，不自动提权。" 20 390 665 85
$timer=New-Object Windows.Forms.Timer; $timer.Interval=500

function Browse-Folder($TextBox) {
    $dialog=New-Object Windows.Forms.FolderBrowserDialog; $dialog.Description='选择目录（只用于读取，不会修改其内容）'
    try { if ($dialog.ShowDialog() -eq 'OK') { $TextBox.Text=$dialog.SelectedPath } } finally { $dialog.Dispose() }
}
function Export-Session {
    if (!$script:Session -or !(Test-Path -LiteralPath (Join-Path $script:Session 'SUMMARY.txt'))) { return }
    try {
        $archive=Export-RecorderSession $script:Session
        $script:Exported=$archive; $output.Text=$archive
        $finished=Get-Content -LiteralPath (Join-Path $script:Session 'finished.json') -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($finished.reason -eq 'collector_error') { $state.Text='采集中途出错，已导出不完整报告。请先查看SUMMARY和events，再手动发送ZIP。' }
        else { $state.Text='采集结束，已生成本地ZIP。先查看报告，再手动发送ZIP；不会自动上传。' }
    } catch { $state.Text='导出未完成，报告已保留。请查看本地文件；也可点击“重试导出”。' }
    $preview.Enabled=$true; $start.Enabled=$true; $mark.Enabled=$false
    $stop.Text='重试导出'; $stop.Enabled=($null -eq $script:Exported)
}
$chooseInstall.Add_Click({ Browse-Folder $install })
$chooseData.Add_Click({ Browse-Folder $data })
$start.Add_Click({
    try {
        if ($script:Collector -and !$script:Collector.HasExited) { return }
        foreach ($value in @($install.Text,$data.Text)) {
            if ($value -and !(Test-Path -LiteralPath $value -PathType Container)) { throw '选择的目录不存在。' }
        }
        $base=Join-Path $PSScriptRoot 'output'
        try {
            [void][IO.Directory]::CreateDirectory($base)
            $writeTest=Join-Path $base ([Guid]::NewGuid().ToString('N')+'.write-test')
            [IO.File]::WriteAllText($writeTest,''); [IO.File]::Delete($writeTest)
        } catch { $base=Join-Path $env:LOCALAPPDATA 'SynapseRecorder\output'; [void][IO.Directory]::CreateDirectory($base) }
        $script:Session=Join-Path $base ('session-'+[DateTime]::Now.ToString('yyyyMMdd-HHmmss')+'-'+[Guid]::NewGuid().ToString('N').Substring(0,6))
        [void][IO.Directory]::CreateDirectory($script:Session)
        [IO.File]::WriteAllText((Join-Path $script:Session 'session.token'),'recorder-session',$script:Utf8)
        $options=@{session_directory=$script:Session; duration_minutes=[int]$duration.Value; backend_port=[int]$port.Value; install_root=$install.Text; data_root=$data.Text}
        Write-JsonFile (Join-Path $script:Session 'local-options.json') $options
        # Paths are passed in a local-only options file, never assembled as
        # executable PowerShell source or placed in the exported archive.
        $launcher=Join-Path $PSScriptRoot 'RunCollector.ps1'
        $args='-NoLogo -NoProfile -ExecutionPolicy Bypass -File "'+$launcher+'" -OptionsPath "'+(Join-Path $script:Session 'local-options.json')+'"'
        $script:Collector=Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -ArgumentList $args -WindowStyle Hidden -PassThru
        $script:FinishHandled=$false; $script:Exported=$null
        $stop.Text='③ 停止并导出'
        $start.Enabled=$false; $mark.Enabled=$true; $stop.Enabled=$true; $preview.Enabled=$true
        $output.Text=$script:Session; $state.Text='正在初始化。请正常启动软件并操作养号模块。'; $timer.Start()
    } catch { [void][Windows.Forms.MessageBox]::Show('无法开始记录。请确认目录可写、脚本已解压且未被系统策略阻止。','记录器') }
})
$mark.Add_Click({
    if ($script:Session) { [IO.File]::WriteAllText((Join-Path $script:Session 'mark.signal'),'mark',$script:Utf8); $state.Text='已提交故障标记，请稍等片刻再停止，保留故障后的现场。' }
})
$stop.Add_Click({
    if ($script:FinishHandled) { Export-Session; return }
    if ($script:Session) { [IO.File]::WriteAllText((Join-Path $script:Session 'stop.signal'),'stop',$script:Utf8); $stop.Enabled=$false; $mark.Enabled=$false; $state.Text='正在结束并整理报告，请稍候；不会停止桌面软件。' }
})
$preview.Add_Click({ if ($script:Session) { Start-Process explorer.exe -ArgumentList ('"'+$script:Session+'"') } })
$timer.Add_Tick({
    if (!$script:Session) { return }
    try {
        $statusPath=Join-Path $script:Session 'status.json'
        if (Test-Path -LiteralPath $statusPath) {
            $status=Get-Content -LiteralPath $statusPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($status.state -ne 'finished' -and $stop.Enabled) { $state.Text="已记录 $($status.elapsed_seconds) 秒 / $($status.samples) 次采样；检测失败 $($status.health_failures) 次；故障标记 $($status.markers) 个；后端端口 $($status.backend_port)（0=未识别）。" }
        }
        if ((Test-Path -LiteralPath (Join-Path $script:Session 'finished.json')) -and !$script:FinishHandled) { $script:FinishHandled=$true; Export-Session; $timer.Stop() }
        elseif ($script:Collector.HasExited -and !$script:FinishHandled) {
            $script:FinishHandled=$true; $timer.Stop(); $start.Enabled=$true; $mark.Enabled=$false; $stop.Enabled=$false
            $state.Text='采集进程意外退出，已有文件仍保留。请查看报告，不要删除现场。'
        }
    } catch { } # A partial status write is retried on the next UI tick.
})
$form.Add_FormClosing({
    param($sender,$eventArgs)
    if ($script:Collector -and !$script:Collector.HasExited) {
        $answer=[Windows.Forms.MessageBox]::Show('记录仍在进行。是否停止？点击“是”后，请等待报告生成再关闭。','记录器','YesNo')
        if ($answer -eq 'Yes') { [IO.File]::WriteAllText((Join-Path $script:Session 'stop.signal'),'stop',$script:Utf8); $state.Text='正在停止，请等待报告生成。' }
        $eventArgs.Cancel=$true
    }
})
if ($SmokeTest) {
    $form.CreateControl(); $form.Dispose(); $timer.Dispose()
    Write-Output 'WinForms construction OK'; exit 0
}
try { [void]$form.ShowDialog() } finally { $timer.Dispose(); $form.Dispose() }
