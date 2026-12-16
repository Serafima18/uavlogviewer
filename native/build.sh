#!/usr/bin/env sh
# Сборка C++-парсера логов для Linux/macOS. Результат: native/libdflog.so (.dylib)
set -e
cd "$(dirname "$0")"
case "$(uname -s)" in
    Darwin) OUT=libdflog.dylib ;;
    *)      OUT=libdflog.so ;;
esac
${CXX:-g++} -O2 -std=c++17 -shared -fPIC -o "$OUT" dflog.cpp
echo "Собрано: $(pwd)/$OUT"
