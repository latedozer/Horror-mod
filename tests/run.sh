#!/bin/bash
# Runs the tests.
#   SDK=/path/to/PluginSDK/include [DUMPS="<1.3.1 dump>:<other dump>:..."] tests/run.sh [extracted game data folder]
# The plugin test is built for Windows like the plugin itself and run under Wine.
# The game code test needs memory dumps of the running game (see plugin/tools/make_patterns.py):
# DUMPS lists them, separated by ':', the 1.3.1 one first; without them it is skipped.
# The mod test needs game data you extracted yourself (see tests/mod.test.js); without the
# folder it is skipped.
set -e
cd "$(dirname "$0")/.."
SDK="${SDK:-../PluginSDK/include}"
[ -f "$SDK/D2RLPlugin/api.h" ] || { echo "Plugin SDK headers not found at $SDK (set SDK=...)"; exit 1; }
mkdir -p plugin/build
x86_64-w64-mingw32-g++ -std=c++20 -O1 -Wall -Wextra -fno-exceptions -fno-rtti -Wno-unknown-pragmas -Wno-missing-field-initializers \
  -I "$SDK" -I plugin -static -o plugin/build/plugin_test.exe tests/plugin_test.cpp -lwinmm -lshell32 -lole32 -luuid
WINEDEBUG=-all wine plugin/build/plugin_test.exe plugin/horror-night.toml
if [ -n "$DUMPS" ]; then
	x86_64-w64-mingw32-g++ -std=c++20 -O2 -static -o plugin/build/game_code_test.exe tests/game_code_test.cpp
	IFS=':' read -ra dumps <<< "$DUMPS"
	if ! WINEDEBUG=-all wine plugin/build/game_code_test.exe "${dumps[@]}" > plugin/build/game_code_test.txt; then
		cat plugin/build/game_code_test.txt
		exit 1
	fi
	tail -1 plugin/build/game_code_test.txt
else
	echo "(game code test skipped: no DUMPS given)"
fi
if [ -n "$1" ]; then
	node tests/mod.test.js "$1"
else
	echo "(mod test skipped: no game data folder given)"
fi
