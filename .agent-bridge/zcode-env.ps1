# zcode bridge runtime env (auto-discovered)
$ZCodeRoot   = 'E:\zcode'
$ZCodeEntry  = 'E:\zcode\resources\glm\zcode.cjs'
$ZCodeHome   = 'C:\Users\gousun\.zcode'
$ZCodeBuiltin = Join-Path $ZCodeHome 'v2\runtime\provider\windows-x86_64\3.14.0\endpoint-78d7c3bef4024722642626fe3669a799\zcode-builtin.json'
$env:ZCODE_BUILTIN_PROVIDER_CONFIG_FILE         = $ZCodeBuiltin
$env:ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE = $ZCodeBuiltin
$env:ZCODE_PERSONAL_PROVIDER_CONFIG_FILE        = Join-Path $ZCodeHome 'v2\provider_config.json'
