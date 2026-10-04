$ErrorActionPreference='Continue'
Set-Location 'E:\PROJECTS\spheribot\xiaozhitemp\pc'
Write-Output '=== single module ==='
python -m unittest tests.test_action_model -v 2>&1 | Select-Object -Last 12
Write-Output '=== full discover ==='
python -m unittest discover -s tests -v 2>&1 | Select-Object -Last 8