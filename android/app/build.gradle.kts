plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Path to a llama.cpp source checkout (pinned tag b13665 recommended).
// Override with: ./gradlew -PllamaCppDir=/path/to/llama.cpp assembleDebug
val llamaCppDir: String =
    (project.findProperty("llamaCppDir") as String?)
        ?: file("../../third_party/llama.cpp").absolutePath

android {
    namespace = "com.roadtrip.spike"
    compileSdk = 35
    ndkVersion = "27.0.12077973"

    defaultConfig {
        applicationId = "com.roadtrip.spike"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.1-spike"

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
        externalNativeBuild {
            cmake {
                cppFlags += listOf("-std=c++17", "-O2")
                arguments += listOf("-DLLAMA_CPP_DIR=$llamaCppDir")
            }
        }
    }

    externalNativeBuild {
        cmake {
            path = file("src/main/cpp/CMakeLists.txt")
            version = "3.22.1"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }

    androidResources {
        // SQLite and GGUF files must stay uncompressed for fast copy / mmap.
        noCompress += listOf("gguf", "sqlite")
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }
}

dependencies {
    // Offline STT. JNA arrives transitively; 0.3.47 is the known-older fallback.
    implementation("com.alphacephei:vosk-android:0.3.75")
}
