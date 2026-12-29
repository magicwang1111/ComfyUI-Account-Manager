@echo off
setlocal
set "SSH=%SystemRoot%\System32\OpenSSH\ssh.exe"
if not exist "%SSH%" exit /b 1
"%SSH%" -tt -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes -o ForwardAgent=no ubuntu@172.16.4.114 sudo -n /usr/local/sbin/am114-admin
if errorlevel 1 echo Registration did not complete. Verify the SSH connection and server status.
pause
