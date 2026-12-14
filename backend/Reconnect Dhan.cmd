@echo off
setlocal
cd /d "%~dp0"
echo NexusTrade - Dhan account controls only. This cannot place strategy orders.
echo Keep this window open for automatic renewal. Close it to disconnect.
python -B -m nexus_next.dhan_dashboard --remember-token --prompt-token
echo Dhan account worker stopped. Check the Dhan tab for details.
pause
