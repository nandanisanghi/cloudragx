@echo off
rem Sends steady test traffic (2 requests/s for 2 hours) to the live AWS test app, so CloudRAG X has live metrics to
rem watch. Start it at least 20-30 minutes before a live demo. Close the window to stop it. Uses the crx-deploy profile.
start "CloudRAG X - AWS traffic (close to stop)" powershell -NoExit -Command "cd '%~dp0'; uv run --directory backend python ../deploy/aws-live/kit.py --profile crx-deploy traffic --rps 2 --minutes 120"
