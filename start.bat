@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY="
python --version >nul 2>nul
if not errorlevel 1 set "PY=python"

if not defined PY (
  py -3 --version >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)

if not defined PY (
  echo.
  echo  未找到 Python 3.9 或更高版本。
  echo  请先安装 Python：https://www.python.org/downloads/
  echo  安装时请勾选 "Add Python to PATH"，然后重新双击本文件。
  echo.
  pause
  exit /b 1
)

echo.
echo  正在启动 DeepSeek Key Guard...
echo  浏览器会自动打开管理后台；关闭此窗口或按 Ctrl+C 可停止服务。
echo.

%PY% app.py --open
if errorlevel 1 (
  echo.
  echo  服务异常退出，请查看上方的错误信息。
  echo  如果提示端口被占用，请修改 config.json 中的 port。
  echo.
  pause
)

endlocal
