FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git gh ca-certificates ripgrep \
 && rm -rf /var/lib/apt/lists/*

# The agent runs with permission checks off, which the CLI refuses as root.
RUN useradd --create-home --uid 1000 assistant \
 && mkdir /data && chown assistant /data
WORKDIR /app
COPY pyproject.toml ./
COPY assistant ./assistant
RUN pip install --no-cache-dir .

USER assistant
ENV DATA_DIR=/data \
    CLAUDE_CONFIG_DIR=/data/claude \
    PYTHONUNBUFFERED=1
VOLUME /data
CMD ["python", "-m", "assistant.bot"]
