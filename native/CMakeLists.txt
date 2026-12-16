# Альтернативная сборка через CMake:
#   cmake -S native -B native/build && cmake --build native/build --config Release
cmake_minimum_required(VERSION 3.15)
project(dflog CXX)
set(CMAKE_CXX_STANDARD 17)
add_library(dflog SHARED dflog.cpp)
if(WIN32)
    set_target_properties(dflog PROPERTIES PREFIX "" OUTPUT_NAME dflog)
endif()
# Кладём библиотеку рядом с reader.py, где её ищет приложение.
set_target_properties(dflog PROPERTIES
    LIBRARY_OUTPUT_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    RUNTIME_OUTPUT_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    LIBRARY_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR}
    RUNTIME_OUTPUT_DIRECTORY_RELEASE ${CMAKE_CURRENT_SOURCE_DIR})
