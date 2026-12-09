@echo off
setlocal EnableExtensions

rem 也可以在下面提前填写“数智自动化平台.exe”所在文件夹。
rem 示例：set "APP_DIR=D:\数智中心\自动化养号\shuzhi-automation-platform"
set "APP_DIR="

rem 如果把软件文件夹拖到本文件上，则自动使用该文件夹。
if not "%~1"=="" set "APP_DIR=%~1"

if not defined APP_DIR (
    echo 请粘贴“数智自动化平台.exe”所在文件夹，然后按回车。
    set /p "APP_DIR=软件安装目录："
)

rem 自动删除路径两侧可能带有的英文双引号。
set "APP_DIR=%APP_DIR:"=%"

if not defined APP_DIR (
    echo.
    echo [失败] 没有输入软件安装目录。
    goto :failed
)

set "PYTHON_EXE=%APP_DIR%\resources\synenv\_python\python.exe"
set "SITE_PACKAGES=%APP_DIR%\resources\synenv\Lib\site-packages"

echo.
echo [1/3] 正在检查软件文件...
if not exist "%PYTHON_EXE%" (
    echo [失败] 没有找到软件自带的 Python：
    echo %PYTHON_EXE%
    echo 请确认输入的是“数智自动化平台.exe”所在文件夹。
    goto :failed
)

if not exist "%SITE_PACKAGES%" (
    echo [失败] 没有找到软件依赖目录：
    echo %SITE_PACKAGES%
    goto :failed
)

echo [2/3] 正在联网下载并安装 SOCKS 代理支持...
set "PYTHONPATH=%SITE_PACKAGES%"
"%PYTHON_EXE%" -m pip install --disable-pip-version-check --upgrade --target "%SITE_PACKAGES%" socksio
if errorlevel 1 (
    echo.
    echo [失败] SOCKS 代理依赖安装失败。
    echo 如果出现 Access denied，请右键本文件并选择“以管理员身份运行”。
    goto :failed
)

echo.
echo [3/3] 正在验证安装结果...
"%PYTHON_EXE%" -c "import socksio; print('socksio OK:', socksio.__file__)"
if errorlevel 1 (
    echo [失败] 安装已经执行，但软件仍无法加载 SOCKS 代理依赖。
    goto :failed
)

echo.
echo ============================================================
echo 安装成功！
echo 请重新启动数智自动化平台，然后重新检测代理 IP 健康状态。
echo ============================================================
pause
exit /b 0

:failed
echo.
echo 请把本窗口的完整错误截图发送给技术人员。
pause
exit /b 1
