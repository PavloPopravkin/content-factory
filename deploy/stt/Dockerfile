# This file, server.py and models.sha256 are copies: the source is named in DECISIONS.md, 2027-01-02. Only this line and those after USER differ.
# TinyASR (github.com/dkaraush/tinyasr, Apache-2.0) from a pinned commit, models from a pinned revision with their sums.
FROM rust:1-slim-bookworm AS lib
ARG TINYASR_COMMIT=1aeee83863b9fd795a8b994965d379735dfdab67
ARG MODELS_REVISION=92e3cd22052e233b2eec70f91f5fafb6ceda338b
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git && rm -rf /var/lib/apt/lists/*
WORKDIR /src
# the repository carries 1.4 GB of models: take the code only
RUN git init -q . && git remote add origin https://github.com/dkaraush/tinyasr.git \
 && git config core.sparseCheckout true && printf '/src/\n/include/\n/Cargo.toml\n/README.md\n/LICENSE\n' > .git/info/sparse-checkout \
 && git fetch -q --depth 1 --filter=blob:none origin "$TINYASR_COMMIT" && git checkout -q FETCH_HEAD \
 && cargo rustc --release --features c-api --crate-type cdylib
COPY models.sha256 /models/
RUN cd /models && for f in en-ru-uk.tzf tinylid.bin silero_vad.onnx; do \
      curl -sfL --retry 3 -o "$f.gz" "https://huggingface.co/TelegramMessenger/TinyASR/resolve/$MODELS_REVISION/models/$f.gz" || exit 1; done \
 && sha256sum -c models.sha256 && gunzip *.gz

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=lib /src/target/release/libtinyasr.so /src/LICENSE /opt/tinyasr/
COPY --from=lib /models /opt/tinyasr/models
COPY server.py /app/server.py
USER 31070:31070
ENV PORT=8178
EXPOSE 8178
ENTRYPOINT ["python", "-u", "/app/server.py"]
