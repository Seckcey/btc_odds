@echo off
title Apex Odds - Private access
echo Connecting to the private trading dashboard...
ssh.exe -t -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:14516:127.0.0.1:14516 btc-bets "cd /srv/kalshi-btc-lab/app && docker compose -f apex_live/compose.yaml exec desk python -m apex_live.login"
if errorlevel 1 pause
