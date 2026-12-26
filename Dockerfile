# Web → APK in one image: FastAPI server + web page + JDK + Android SDK +
# Gradle + the WebView template.
FROM eclipse-temurin:21-jdk

# cmdline-tools: latest from dl.google.com/android/repository/repository2-3.xml.
ARG CMDLINE_TOOLS=16111833
ARG GRADLE_VERSION=9.9.1

ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    GRADLE_HOME=/opt/gradle
ENV PATH=$PATH:$ANDROID_HOME/platform-tools:$GRADLE_HOME/bin

RUN apt-get update \
 && apt-get install -y --no-install-recommends unzip curl git \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL -o /tmp/gradle.zip https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip \
 && unzip -q /tmp/gradle.zip -d /opt \
 && mv /opt/gradle-${GRADLE_VERSION} $GRADLE_HOME \
 && rm /tmp/gradle.zip

# cmdline-tools are only needed for sdkmanager here; they are removed in the same layer
# (their bundled jars are a large share of trivy findings and nothing uses them later).
RUN curl -fsSL -o /tmp/clt.zip https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS}_latest.zip \
 && unzip -q /tmp/clt.zip -d /tmp/clt \
 && (yes | /tmp/clt/cmdline-tools/bin/sdkmanager --sdk_root=$ANDROID_HOME --licenses > /dev/null) \
 && /tmp/clt/cmdline-tools/bin/sdkmanager --sdk_root=$ANDROID_HOME --install "platform-tools" "platforms;android-36" "build-tools;36.1.0" > /dev/null \
 && rm -rf /tmp/clt /tmp/clt.zip

# sdkmanager unpacks tools as 0744; the server (user app) signs with these two.
RUN chmod a+x $ANDROID_HOME/build-tools/36.1.0/zipalign $ANDROID_HOME/build-tools/36.1.0/apksigner

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv \
 && rm -rf /var/lib/apt/lists/*

ENV LANG=C.UTF-8 \
    GRADLE_USER_HOME=/opt/gradle-home \
    PATH=/opt/venv/bin:$PATH

COPY server/requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv \
 && pip install --no-cache-dir -r /tmp/requirements.txt

# Builds run as an unprivileged user; /release is the keystore volume.
RUN useradd --create-home --uid 10001 app \
 && mkdir -p /opt/web2apk $GRADLE_USER_HOME /release \
 && chown app:app /opt/web2apk $GRADLE_USER_HOME /release
USER app

# Warm-up: one full build of the template puts plugins, dependencies and
# build-cache entries into GRADLE_USER_HOME, so real builds run --offline.
# Its task count drives the progress bar (server/main.py: GRADLE_TASKS).
COPY --chown=app:app android-template /opt/web2apk/android-template
RUN cp -r /opt/web2apk/android-template /tmp/warm \
 && (gradle --no-daemon --console=plain -p /tmp/warm assembleRelease > /tmp/warm.log 2>&1 \
     || (tail -n 60 /tmp/warm.log; exit 1)) \
 && grep -c '^> Task ' /tmp/warm.log > /opt/web2apk/gradle-tasks \
 && rm -rf /tmp/warm /tmp/warm.log

COPY --chown=app:app server /opt/web2apk/server
COPY --chown=app:app web /opt/web2apk/web

WORKDIR /opt/web2apk/server
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
