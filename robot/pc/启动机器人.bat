@echo off
chcp 65001 >nul
title 小a 机器人控制台（处理阶段 + Web UI）
rem ============================================================
rem  小a 一键启动（设计 §10）
rem   1. Laya 服务会自动拉起（用 F:\laya\.venv 的 python，无需手动开）；
rem      首次冷加载模型约 69 秒，之后常驻。
rem   2. 处理管线 + Web UI（默认 http://127.0.0.1:8080，config.json 可改）。
rem   3. 正常退出（Ctrl+C）直接关窗；异常退出时窗口停住显示报错。
rem ============================================================
cd /d %~dp0
python run_robot.py --config config.json
if errorlevel 1 pause
