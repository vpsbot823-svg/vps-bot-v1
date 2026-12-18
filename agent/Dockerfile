FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    proot curl ca-certificates tar xz-utils procps \
    && rm -rf /var/lib/apt/lists/*
# sshx static binary (verify this URL matches sshx's current release location)
RUN curl -sSf https://s3.amazonaws.com/sshx/sshx-x86_64-unknown-linux-musl.tar.gz | tar -xz -C /usr/local/bin
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent.py .
CMD ["sh", "-c", "uvicorn agent:app --host 0.0.0.0 --port ${PORT:-8000}"]
