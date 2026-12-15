FROM debian:bookworm-slim AS build
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential ca-certificates cmake curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN curl --fail --silent --show-error --location --retry 3 \
      https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/refs/tags/v1.8.2 -o /tmp/whisper.tar.gz \
    && tar -xzf /tmp/whisper.tar.gz --strip-components=1
# v1.8.2 cleans up successful conversions. Also discard files on a decoder error.
RUN sed -i '/if (!is_converted) {/a\                std::remove(temp_filename.c_str());\n                std::remove((temp_filename + "_temp.wav").c_str());' examples/server/server.cpp
RUN cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF \
      -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=ON \
    && cmake --build build --target whisper-server --parallel 4

# The upstream models README links to the model's SHA-256 on Hugging Face.
RUN curl --fail --silent --show-error --location --retry 3 \
      https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin \
      -o /tmp/ggml-large-v3-turbo-q5_0.bin \
    && echo '394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2  /tmp/ggml-large-v3-turbo-q5_0.bin' \
      | sha256sum --check

FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/build/bin/whisper-server /usr/local/bin/whisper-server
COPY --from=build /tmp/ggml-large-v3-turbo-q5_0.bin /opt/whisper/ggml-large-v3-turbo-q5_0.bin
COPY --chmod=755 ffmpeg-local /usr/local/bin/ffmpeg
WORKDIR /tmp
USER 65534:65534
EXPOSE 8178
ENTRYPOINT ["whisper-server", "--host", "0.0.0.0", "--port", "8178", "--convert", "--language", "auto", "--no-context", "--no-gpu", "--model", "/opt/whisper/ggml-large-v3-turbo-q5_0.bin"]
CMD ["--threads", "8"]
