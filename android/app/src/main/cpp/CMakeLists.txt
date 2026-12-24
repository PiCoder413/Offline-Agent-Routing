cmake_minimum_required(VERSION 3.22.1)
project(roadtrip_llama_jni CXX)

# Path to a llama.cpp source checkout (tag b13665 recommended). Passed by
# app/build.gradle.kts via -DLLAMA_CPP_DIR=<path>.
set(LLAMA_CPP_DIR "" CACHE PATH "Path to llama.cpp source checkout")
if(NOT LLAMA_CPP_DIR)
    message(FATAL_ERROR "Set -DLLAMA_CPP_DIR=/path/to/llama.cpp (tag b13665 recommended)")
endif()

set(LLAMA_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_TOOLS OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_SERVER OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_COMMON OFF CACHE BOOL "" FORCE)
set(LLAMA_CURL OFF CACHE BOOL "" FORCE)
set(GGML_OPENMP OFF CACHE BOOL "" FORCE)

add_subdirectory(${LLAMA_CPP_DIR} ${CMAKE_BINARY_DIR}/llama.cpp_build EXCLUDE_FROM_ALL)

add_library(roadtrip_llama_jni SHARED llama_jni.cpp)
target_include_directories(roadtrip_llama_jni PRIVATE
    ${LLAMA_CPP_DIR}/include
    ${LLAMA_CPP_DIR}/ggml/include
)

find_library(log-lib log)
target_link_libraries(roadtrip_llama_jni PRIVATE llama ${log-lib})
