cmake_minimum_required(VERSION 3.21)
project(comma_native_receiver LANGUAGES C CXX)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
add_subdirectory(../native-receiver-probe dependencies)
add_library(comma_receiver SHARED receiver.cpp)
target_compile_features(comma_receiver PRIVATE cxx_std_17)
target_link_libraries(comma_receiver PRIVATE LibDataChannel::LibDataChannel)
if(ANDROID)
    target_link_options(comma_receiver PRIVATE
        "-Wl,--hash-style=sysv" "-Wl,--no-undefined" "-Wl,--exclude-libs,ALL")
else()
    string(TOLOWER "${CMAKE_SYSTEM_NAME}" jni_platform)
    if(NOT EXISTS "$ENV{JAVA_HOME}/include/jni.h" OR
       NOT EXISTS "$ENV{JAVA_HOME}/include/${jni_platform}/jni_md.h")
        message(FATAL_ERROR "JAVA_HOME must point at a JDK with JNI headers")
    endif()
    target_include_directories(comma_receiver PRIVATE
        "$ENV{JAVA_HOME}/include" "$ENV{JAVA_HOME}/include/${jni_platform}")
endif()
