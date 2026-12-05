@echo off
rem Starts CloudRAG X in two windows of its own (backend + website), so closing Claude or a terminal tab does not
rem stop it. Close those two windows to stop it. Login: admin@cloudragx.local / admin12345 (local development only).

netstat -ano | findstr /R /C:":8000 .*LISTENING" >nul && (
  echo Port 8000 is already in use: CloudRAG X backend is probably running already.
) || (
  start "CloudRAG X - backend (keep open)" powershell -NoExit -Command "cd '%~dp0backend'; uv run python -m cloudragx.cli serve --port 8000"
)

netstat -ano | findstr /R /C:":3000 .*LISTENING" >nul && (
  echo Port 3000 is already in use: CloudRAG X website is probably running already.
) || (
  start "CloudRAG X - website (keep open)" powershell -NoExit -Command "cd '%~dp0web'; npm run dev"
)

echo Waiting for the website to start...
timeout /t 12 >nul
start "" http://localhost:3000
