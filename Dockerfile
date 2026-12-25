FROM python:3.12-slim
ARG INSTALL_EXTRAS=""
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml setup.py MANIFEST.in README.md LICENSE ./
COPY super_agent ./super_agent
COPY web ./web
RUN if [ -n "$INSTALL_EXTRAS" ]; then pip install ".[$INSTALL_EXTRAS]"; else pip install .; fi \
    && python -c "from super_agent.web_api.host import WebServer" \
    && useradd --create-home --uid 10001 agent \
    && mkdir -p /var/lib/super-agent && chown agent:agent /var/lib/super-agent
USER agent
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/status', timeout=3)"
ENTRYPOINT ["super-agent"]
CMD ["--host", "0.0.0.0", "--state-dir", "/var/lib/super-agent"]
