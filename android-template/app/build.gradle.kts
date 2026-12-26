plugins {
    id("com.android.application")
}

android {
    namespace = "web2apk.app"
    compileSdk = 36
    buildToolsVersion = "36.1.0"

    defaultConfig {
        // The server passes a generated id per URL: -Pweb2apk.appId=web2apk.generated.a1b2c3d4
        applicationId = (findProperty("web2apk.appId") as String?) ?: "web2apk.generated.template"
        minSdk = 24
        targetSdk = 36
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        release {
            // Left unsigned here: the server zipaligns and signs with its own keystore.
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    lint {
        checkReleaseBuilds = false
    }

    dependenciesInfo {
        includeInApk = false
    }
}

